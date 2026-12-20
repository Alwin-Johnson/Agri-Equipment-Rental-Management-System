"""One-click re-plan after a breakdown: move every scheduled booking off a broken machine in one go.

``preview_replan`` only proposes (it runs the scheduler for each booking in queue order and rolls everything back).
``apply_replan`` writes the rows staff ticked: the old assignment is switched off (never deleted), a new active one is
created with the same clash checks as the normal assign form, and the farmer is told after the transaction commits.
"""

from dataclasses import dataclass
from datetime import datetime
from functools import partial

from django.db import IntegrityError, transaction
from django.db.backends.postgresql.psycopg_any import DateTimeTZRange
from django.db.models import Q
from django.utils import timezone

from core.models import Machine, Operator
from notifications.service import notify
from .notices import scheduled_replacement_text
from .models import Assignment, Booking, deactivate_assignments
from .rain import rain_status, waiting_message
from .scheduler import propose
from .scheduling import day_label, operator_busy_clash, unavailability_message
from .status import transition
from .travel import machine_busy_clash


class _Rollback(Exception):
    """Raised inside the preview transaction so that nothing it wrote is kept."""


class _Clash(Exception):
    """A proposed machine or operator is busy; the message says which."""


@dataclass
class ReplanRow:
    """One affected booking and where it would go. ``proposal`` is None when no machine is free in its window."""

    booking: Booking
    old_assignment: Assignment
    proposal: object = None

    @property
    def booking_id(self):
        return self.booking.pk


@dataclass
class ReplanChoice:
    """A ticked row from the preview page: the proposal to apply, or ``machine_id=None`` to send it back to the queue."""

    booking_id: int
    machine_id: int | None = None
    operator_id: int | None = None
    start: datetime | None = None
    end: datetime | None = None
    travel_minutes: int = 0
    companion_machine_id: int | None = None


@dataclass
class ReplanResult:
    booking: Booking
    outcome: str  # "moved", "queued", "failed" or "skipped"
    detail: str
    assignment: Assignment | None = None


def affected_assignments(machine, now=None):
    """Active assignments of ``machine`` for SCHEDULED bookings whose slot ends after ``now``, in fair queue order."""
    now = now or timezone.now()
    return list(
        Assignment.objects.filter(
            Q(machine=machine) | Q(companion_machine=machine),
            is_active=True, booking__status=Booking.Status.SCHEDULED, slot__endswith__gt=now,
        ).select_related("booking__farmer", "booking__village", "booking__machine_type", "machine", "companion_machine", "operator")
        .order_by("booking__created_at", "booking__pk")
    )


def affected_bookings(machine, now=None):
    """The bookings that need a new slot because ``machine`` is out, in fair queue order."""
    return [assignment.booking for assignment in affected_assignments(machine, now)]


def preview_replan(machine, now=None):
    """``[ReplanRow]``: for each affected booking in queue order, the scheduler's proposal on another machine.

    Proposals are made one after another and each counts the ones before it, so two bookings are never offered the
    same machine and time. Everything is rolled back at the end: the preview writes nothing.
    """
    now = now or timezone.now()
    assignments = affected_assignments(machine, now)
    rows = [ReplanRow(booking=a.booking, old_assignment=a) for a in assignments]
    try:
        with transaction.atomic():
            deactivate_assignments(Assignment.objects.filter(pk__in=[a.pk for a in assignments]))
            Booking.objects.filter(pk__in=[a.booking_id for a in assignments]).update(status=Booking.Status.QUEUED)
            for row in rows:
                booking = Booking.objects.select_related("farmer", "village", "machine_type").get(pk=row.booking_id)
                proposal = propose(booking, now=now, exclude_machine=machine)
                row.proposal = proposal
                if proposal is not None:
                    # A real row, so the next proposal sees this slot as taken. It is rolled back below.
                    Assignment.objects.create(
                        booking=booking, machine=proposal.machine, companion_machine=proposal.companion_machine,
                        operator=proposal.operator,
                        slot=DateTimeTZRange(proposal.start, proposal.end), travel_minutes=proposal.travel_minutes,
                    )
            raise _Rollback
    except _Rollback:
        pass
    return rows


def choices_from_rows(rows):
    """Every row of a preview as a ``ReplanChoice`` (the default: apply them all)."""
    return [
        ReplanChoice(
            booking_id=row.booking_id,
            machine_id=row.proposal.machine.pk if row.proposal else None,
            operator_id=row.proposal.operator.pk if row.proposal else None,
            start=row.proposal.start if row.proposal else None, end=row.proposal.end if row.proposal else None,
            travel_minutes=row.proposal.travel_minutes if row.proposal else 0,
            companion_machine_id=row.proposal.companion_machine.pk if row.proposal and row.proposal.companion_machine else None,
        )
        for row in rows
    ]


def requeued_message(booking, machine):
    return (
        f"नमस्ते {booking.farmer.name} जी, {machine} खराब हो जाने से आपकी {booking.machine_type} की बुकिंग का समय रद्द हुआ है। "
        "आप कतार में हैं, नया समय तय होते ही बताया जाएगा। – धरती एग्री रेंटल्स"
    )


def apply_replan(machine, staff_user, choices, now=None):
    """Apply the ticked rows in one transaction and return a ``ReplanResult`` per row, in the order given.

    Each booking runs in its own savepoint, so a clash on one (the database refuses double-booking) is reported
    for that booking and never undoes the others. Farmers are notified after the transaction commits.
    """
    now = now or timezone.now()
    username = staff_user.get_username() if staff_user is not None else "staff"
    results = []
    with transaction.atomic():
        for choice in choices:
            booking = Booking.objects.select_for_update().select_related("farmer", "village", "machine_type").filter(
                pk=choice.booking_id,
            ).first()
            old = booking.assignments.filter(
                Q(machine=machine) | Q(companion_machine=machine), is_active=True,
            ).first() if booking else None
            if booking is None or old is None or booking.status != Booking.Status.SCHEDULED:
                results.append(ReplanResult(
                    booking or Booking(pk=choice.booking_id), "skipped",
                    "Already changed: it is no longer scheduled on this machine.",
                ))
                continue
            try:
                with transaction.atomic():
                    results.append(_apply_one(booking, old, machine, choice, username))
            except _Clash as clash:
                results.append(ReplanResult(booking, "failed", f"{clash} Nothing was changed for this booking."))
            except IntegrityError:
                results.append(ReplanResult(
                    booking, "failed", "Someone else took that machine or operator just now. Nothing was changed for this booking.",
                ))
    for result in results:
        if result.outcome == "moved":
            text = scheduled_replacement_text(result.booking, result.assignment)
            key = f"booking_changed:{result.assignment.pk}"
        elif result.outcome == "queued":
            text, key = requeued_message(result.booking, machine), f"booking_requeued:{result.booking.pk}:{now:%Y%m%d%H%M%S}"
        else:
            continue
        transaction.on_commit(partial(notify, farmer=result.booking.farmer, template_key=key, text=text))
    return results


def _apply_one(booking, old, machine, choice, username):
    if choice.machine_id is None:
        old.is_active = False
        old.save(update_fields=["is_active"])
        transition(booking, Booking.Status.QUEUED)
        note = f"Moved back to the queue after {machine} broke down ({username}, {day_label(timezone.localdate())})."
        booking.notes = f"{booking.notes}\n{note}" if booking.notes else note
        booking.save(update_fields=["notes", "updated_at"])
        return ReplanResult(booking, "queued", "No free slot in the requested dates, so it is back in the queue.")

    new_machine = Machine.objects.filter(pk=choice.machine_id).first()
    operator = Operator.objects.filter(pk=choice.operator_id, is_active=True).first()
    if new_machine is None or operator is None or new_machine.pk == machine.pk or new_machine.status != Machine.Status.AVAILABLE:
        return ReplanResult(booking, "failed", "That machine or operator is no longer available.")
    companion = None
    if booking.machine_type.requires_machine_type_id:
        companion = Machine.objects.filter(
            pk=choice.companion_machine_id,
            machine_type_id=booking.machine_type.requires_machine_type_id,
            status=Machine.Status.AVAILABLE,
        ).first()
        if companion is None or companion.pk in (machine.pk, new_machine.pk):
            return ReplanResult(booking, "failed", "The required companion machine is no longer available.")
    rain = rain_status(booking)
    if rain["waiting"] and "Rain rule overridden" not in booking.notes:
        return ReplanResult(booking, "failed", waiting_message(booking, rain))
    start, end = choice.start, choice.end
    old.is_active = False
    old.save(update_fields=["is_active"])
    for res in (new_machine, companion):
        if res is not None and machine_busy_clash(res, start, end, choice.travel_minutes, exclude_booking=booking):
            raise _Clash(f"{res} is already booked then.")
    if op_clash := operator_busy_clash(operator, start, end):
        if op_clash.unavailability is not None:
            raise _Clash(f"{unavailability_message(operator, op_clash.unavailability)}.")
        raise _Clash(f"{operator} is already booked then.")
    assignment = Assignment.objects.create(
        booking=booking, machine=new_machine, companion_machine=companion, operator=operator,
        slot=DateTimeTZRange(start, end), travel_minutes=choice.travel_minutes,
    )
    return ReplanResult(booking, "moved", f"Now on {new_machine} with {operator}.", assignment)
