"""Group bookings: member requests, a per-group summary and scheduling a whole group at once."""

from collections import Counter
from datetime import timedelta
from decimal import ROUND_CEILING, Decimal
from functools import partial

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.backends.postgresql.psycopg_any import DateTimeTZRange
from django.db.models import Q
from django.utils import timezone

from notifications.messages import booking_message
from notifications.service import notify
from .estimates import estimate_price
from .models import Assignment, Booking
from .notices import notify_booking_saved
from .rain import apply_override, group_waiting_message, rain_waiting
from .scheduling import (
    CLOSE_HOUR, OPEN_HOUR, day_label, day_window, operator_busy_clash, time_label, unavailability_message,
)
from .status import transition
from .travel import describe_machine_clash, machine_busy_clash, travel_for, travel_minutes as drive_minutes

OPEN_BOOKING_STATUSES = (Booking.Status.REQUESTED, Booking.Status.QUEUED)
SLOT_STEP_MINUTES = 15
WORKING_DAY = timedelta(hours=CLOSE_HOUR - OPEN_HOUR)


def group_bookings(group):
    return (
        Booking.objects.filter(group=group)
        .select_related("farmer", "village", "machine_type", "group")
        .order_by("village__name", "pk")
    )


def group_summary(group):
    """Totals, estimates and status counts for a group. Cancelled bookings are left out of the totals."""
    bookings = list(group_bookings(group))
    active = {
        assignment.booking_id: assignment
        for assignment in Assignment.objects.filter(is_active=True, booking__group=group)
        .select_related("machine", "operator")
    }
    live = [booking for booking in bookings if booking.status != Booking.Status.CANCELLED]
    agreed_total = Decimal("0.00")
    normal_total = Decimal("0.00")
    for booking in live:
        window = (booking.machine_type, booking.area_acres, booking.preferred_from, booking.preferred_to)
        agreed = estimate_price(*window, group=group)
        normal = estimate_price(*window)
        agreed_total += agreed["total"] or Decimal("0.00")
        normal_total += normal["total"] or Decimal("0.00")
    counts = Counter(booking.status for booking in bookings)
    return {
        "members": [(booking, active.get(booking.pk)) for booking in bookings],
        "member_count": len(live),
        "total_acres": sum((booking.area_acres for booking in live), Decimal("0.00")),
        "agreed_total": agreed_total,
        "normal_total": normal_total,
        "savings": normal_total - agreed_total,
        "status_counts": [(label, counts.get(key, 0)) for key, label in Booking.Status.choices],
    }


def add_member_booking(
    group, *, farmer, area_value, area_unit, preferred_from, preferred_to,
    village=None, machine_type=None, notes="", source=Booking.Source.WALK_IN,
):
    """Create a REQUESTED booking for a farmer in this group. Village and machine type default from the group."""
    village = village or group.village
    machine_type = machine_type or group.machine_type
    if machine_type is None:
        raise ValidationError("Choose a machine type for this field, or set a default machine type on the group.")
    booking = Booking(
        group=group, farmer=farmer, village=village, machine_type=machine_type,
        area_value=area_value, area_unit=area_unit, preferred_from=preferred_from, preferred_to=preferred_to,
        notes=notes, source=source, status=Booking.Status.REQUESTED,
    )
    booking.full_clean(exclude=["area_acres"])
    booking.save()
    notify_booking_saved(booking, None)
    return booking


def slot_length(booking, hours_per_acre=None):
    """Default slot: one hour or the acre count in hours, whichever is longer, rounded up to 15 minutes.

    The single-booking assign form has no default slot of its own, so this rule is the fallback the brief sets.
    """
    per_acre = Decimal(hours_per_acre) if hours_per_acre is not None else Decimal("1")
    hours = max(Decimal("1"), Decimal(booking.area_acres) * per_acre)
    steps = (hours * 60 / SLOT_STEP_MINUTES).to_integral_value(rounding=ROUND_CEILING)
    return timedelta(minutes=int(steps) * SLOT_STEP_MINUTES)


def working_slot(candidate, duration):
    """Place a slot of ``duration`` at or after ``candidate``, inside working hours (OPEN_HOUR to CLOSE_HOUR).

    A start before opening moves to opening time that day. A slot that would end after closing moves to
    the next day's opening time. Slots are never split.
    """
    day = timezone.localtime(candidate).date()
    open_at, close_at = day_window(day)
    start = max(candidate, open_at)
    if start + duration > close_at:
        start = day_window(day + timedelta(days=1))[0]
    return start, start + duration


def clash_message(booking, machine, operator, start, end, travel=0):
    busy = machine_busy_clash(machine, start, end, travel)
    if busy is not None and busy.kind != "slot":
        return (
            f"Booking {booking.pk} for {booking.farmer} can't be scheduled: "
            f"{describe_machine_clash(machine, busy, start, travel)} Nothing was scheduled."
        )
    resource, clash = machine, Assignment.objects.filter(is_active=True, machine=machine, slot__overlap=DateTimeTZRange(start, end)).select_related("booking__farmer").first()
    if clash is None:
        op_clash = operator_busy_clash(operator, start, end, select_booking=True)
        if op_clash and op_clash.unavailability is not None:
            return (
                f"Booking {booking.pk} for {booking.farmer} can't be scheduled: "
                f"{unavailability_message(operator, op_clash.unavailability)}. Nothing was scheduled."
            )
        resource = operator
        clash = op_clash.assignment if op_clash else None
    other = f" for {clash.booking.farmer}" if clash else ""
    return (
        f"Booking {booking.pk} for {booking.farmer} can't be scheduled from {time_label(start)} on "
        f"{day_label(timezone.localtime(start))} to {time_label(end)} on {day_label(timezone.localtime(end))}: "
        f"{resource} is already booked then{other}. Nothing was scheduled."
    )


def assign_group(
    group, *, machine, operator, start, travel_minutes=None, hours_per_acre=None,
    rain_override_by=None, companion_machine=None,
):
    """Schedule every open member booking back to back on one machine and operator.

    Travel: a typed ``travel_minutes`` is the gap between every pair of bookings. ``None`` (blank) works it out
    per booking: the first booking travels from the machine's origin (see ``travel_for``) and each later one
    from the previous booking's village. Each assignment stores the travel that leads into it.

    Slots stay inside working hours (OPEN_HOUR to CLOSE_HOUR, local time): a start before opening moves to
    opening time, and a slot that would run past closing moves to the next day's opening time. A booking
    longer than one working day raises ValidationError rather than being split.

    Rain: bookings that need rain and are still short of 100 mm refuse the whole run. Passing ``rain_override_by``
    (the username) schedules them anyway and notes the override on each booking.

    All or nothing: if any slot clashes, the whole call is rolled back and ValidationError is raised.
    """
    assignments = []
    notifications = []
    cursor = start
    previous_end = None
    previous_village = None
    with transaction.atomic():
        open_bookings = list(
            group_bookings(group).select_for_update(of=("self",))
            .filter(status__in=OPEN_BOOKING_STATUSES)
            .filter(~Q(assignments__is_active=True))
        )
        if not open_bookings:
            raise ValidationError("There are no open bookings in this group to schedule.")
        waiting = rain_waiting(open_bookings)
        if waiting and rain_override_by is None:
            raise ValidationError(group_waiting_message(waiting))
        for booking, status in waiting:
            apply_override(booking, rain_override_by, status)
        for index, booking in enumerate(open_bookings):
            required_type_id = booking.machine_type.requires_machine_type_id
            if required_type_id and (
                companion_machine is None or companion_machine.machine_type_id != required_type_id
                or companion_machine.pk == machine.pk
            ):
                raise ValidationError(
                    f"Booking {booking.pk} for {booking.farmer} requires a {booking.machine_type.requires_machine_type} companion machine."
                )
            duration = slot_length(booking, hours_per_acre)
            if duration > WORKING_DAY:
                raise ValidationError(
                    f"Booking {booking.pk} for {booking.farmer} needs {duration.total_seconds() / 3600:g} hours, "
                    f"which is longer than one working day ({OPEN_HOUR}:00 to {CLOSE_HOUR}:00). "
                    "Schedule it by hand instead."
                )
            if travel_minutes is not None:
                travel = travel_minutes
            elif index == 0:
                travel = travel_for(machine, booking, start)[0]
            else:
                travel = drive_minutes(previous_village, booking.village) or 0
            if previous_end is not None:
                cursor = previous_end + timedelta(minutes=travel)
            slot_start, end = working_slot(cursor, duration)
            cursor = slot_start
            for res in (machine, companion_machine if booking.machine_type.requires_machine_type_id else None):
                if res is None:
                    continue
                res_clash = machine_busy_clash(res, slot_start, end, travel)
                if res_clash is not None:
                    if res_clash.kind == "slot":
                        raise ValidationError(clash_message(booking, res, operator, slot_start, end))
                    raise ValidationError(
                        f"Booking {booking.pk} for {booking.farmer} can't be scheduled: "
                        f"{describe_machine_clash(res, res_clash, slot_start, travel)} Nothing was scheduled."
                    )
            if operator_busy_clash(operator, slot_start, end) is not None:
                raise ValidationError(clash_message(booking, machine, operator, slot_start, end, travel))
            try:
                with transaction.atomic():
                    assignment = Assignment.objects.create(
                        booking=booking, machine=machine,
                        companion_machine=companion_machine if booking.machine_type.requires_machine_type_id else None,
                        operator=operator,
                        slot=DateTimeTZRange(cursor, end), travel_minutes=travel,
                    )
            except IntegrityError as error:
                if getattr(getattr(error.__cause__, "diag", None), "constraint_name", None) not in (
                    "no_machine_double_booking", "no_machine_reservation_overlap", "no_operator_double_booking",
                ):
                    raise
                raise ValidationError(clash_message(booking, machine, operator, cursor, end, travel)) from error
            transition(booking, Booking.Status.SCHEDULED)
            notifications.append(partial(
                notify, farmer=booking.farmer, template_key=f"booking_confirmed:{assignment.pk}",
                text=booking_message(booking, assignment),
            ))
            assignments.append(assignment)
            previous_end = end
            previous_village = booking.village
        for callback in notifications:
            transaction.on_commit(callback)
    return assignments
