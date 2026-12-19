from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.backends.postgresql.psycopg_any import DateTimeTZRange
from django.urls import reverse
from django.utils import timezone as django_timezone

from bookings.models import Assignment, Booking
from bookings.services import (
    booking_summary_text,
    create_booking_from_bot,
    farmer_bookings,
    farmer_cancel_booking,
)
from bookings.status import ALLOWED, InvalidTransition, allowed_next, can_transition, transition
from core.models import Farmer, Machine, Operator, TelegramBookingLimits
from notifications.models import NotificationLog
from test_staff_pages import assignment_data, office  # noqa: F401


@pytest.fixture
def new_booking(farmer, machine_type):
    def create_booking(**overrides):
        fields = {
            "farmer": farmer,
            "machine_type": machine_type,
            "village": farmer.village,
            "area_value": Decimal("1.00"),
            "area_unit": Booking.AreaUnit.ACRE,
            "preferred_from": date(2026, 7, 1),
            "preferred_to": date(2026, 7, 2),
        }
        return Booking.objects.create(**(fields | overrides))

    return create_booking


@pytest.fixture
def calendars(machine_type):
    machines = [
        Machine.objects.create(name=f"Seed drill {i}", machine_type=machine_type)
        for i in (1, 2)
    ]
    operators = [
        Operator.objects.create(name=f"Operator {i}", phone=f"900000001{i}", hourly_pay=Decimal("250.00"))
        for i in (1, 2)
    ]
    start = datetime(2026, 7, 1, 4, tzinfo=timezone.utc)
    first_slot = (start, start + timedelta(hours=2))
    overlapping_slot = (start + timedelta(hours=1), start + timedelta(hours=3))
    return machines, operators, first_slot, overlapping_slot


def test_bigha_booking_uses_district_conversion(new_booking):
    booking = new_booking(area_unit=Booking.AreaUnit.BIGHA, area_value=Decimal("5.00"))
    assert booking.area_acres == Decimal("3.10")
    booking.refresh_from_db()
    assert booking.area_acres == Decimal("3.10")
    assert booking.requires_rain is True
    assert new_booking(requires_rain=False).requires_rain is False


def test_active_assignments_cannot_overlap_on_same_machine(new_booking, calendars):
    machines, operators, first_slot, overlapping_slot = calendars
    first = new_booking()
    second = new_booking()
    Assignment.objects.create(booking=first, machine=machines[0], operator=operators[0], slot=first_slot)

    with pytest.raises(IntegrityError, match="no_machine_double_booking"), transaction.atomic():
        Assignment.objects.create(
            booking=second, machine=machines[0], operator=operators[1], slot=overlapping_slot,
        )


def test_inactive_assignment_allows_overlap(new_booking, calendars):
    machines, operators, first_slot, overlapping_slot = calendars
    first = Assignment.objects.create(
        booking=new_booking(), machine=machines[0], operator=operators[0], slot=first_slot,
    )
    first.is_active = False
    first.save(update_fields=["is_active"])
    second = Assignment.objects.create(
        booking=new_booking(), machine=machines[0], operator=operators[0], slot=overlapping_slot,
    )

    assert second.is_active
    assert Assignment.objects.filter(machine=machines[0]).count() == 2


def test_active_assignments_cannot_overlap_for_same_operator(new_booking, calendars):
    machines, operators, first_slot, overlapping_slot = calendars
    first = new_booking()
    second = new_booking()
    Assignment.objects.create(booking=first, machine=machines[0], operator=operators[0], slot=first_slot)

    with pytest.raises(IntegrityError, match="no_operator_double_booking"), transaction.atomic():
        Assignment.objects.create(
            booking=second, machine=machines[1], operator=operators[0], slot=overlapping_slot,
        )


def test_booking_cannot_have_two_active_assignments(new_booking, calendars):
    machines, operators, first_slot, overlapping_slot = calendars
    booking = new_booking()
    Assignment.objects.create(booking=booking, machine=machines[0], operator=operators[0], slot=first_slot)

    with pytest.raises(IntegrityError, match="one_active_assignment_per_booking"), transaction.atomic():
        Assignment.objects.create(
            booking=booking, machine=machines[1], operator=operators[1], slot=overlapping_slot,
        )


def test_booking_retains_inactive_assignment_when_replanned(new_booking, calendars):
    machines, operators, first_slot, overlapping_slot = calendars
    booking = new_booking()
    assert booking.active_assignment is None
    old = Assignment.objects.create(
        booking=booking, machine=machines[0], operator=operators[0], slot=first_slot, is_active=False,
    )
    active = Assignment.objects.create(
        booking=booking, machine=machines[0], operator=operators[0], slot=overlapping_slot,
    )

    assert booking.active_assignment == active
    assert set(booking.assignments.all()) == {old, active}


# --- status rules -----------------------------------------------------------


@pytest.mark.parametrize(
    ("source", "target"),
    [(src, dst) for src, targets in ALLOWED.items() for dst in targets],
)
def test_allowed_status_transitions_succeed(new_booking, source, target):
    booking = new_booking(status=source)
    assert can_transition(booking, target)
    assert target in allowed_next(booking)
    booking.notes = "unsaved note"
    before_updated = booking.updated_at

    transition(booking, target)

    booking.refresh_from_db()
    assert booking.status == target
    assert booking.updated_at >= before_updated
    assert booking.notes == ""


@pytest.mark.parametrize(
    ("source", "target"),
    [
        (src, dst)
        for src in Booking.Status
        for dst in Booking.Status
        if dst not in ALLOWED[src]
    ],
)
def test_disallowed_status_transitions_raise_invalid_transition(new_booking, source, target):
    booking = new_booking(status=source)
    assert not can_transition(booking, target)

    with pytest.raises(InvalidTransition, match="can't be"):
        transition(booking, target)

    booking.refresh_from_db()
    assert booking.status == source


def test_transition_save_false_validates_without_writing_db(new_booking):
    booking = new_booking(status=Booking.Status.REQUESTED)
    transition(booking, Booking.Status.QUEUED, save=False)
    assert booking.status == Booking.Status.QUEUED
    booking.refresh_from_db()
    assert booking.status == Booking.Status.REQUESTED

    with pytest.raises(InvalidTransition):
        transition(booking, Booking.Status.COMPLETED, save=False)


def test_views_enforce_status_rules_and_hide_disallowed_actions(office, new_booking, calendars):
    machines, operators, first_slot, _ = calendars
    operators[0].can_operate.add(machines[0].machine_type)
    machine_data = {"machine": machines[0].pk, "operator": operators[0].pk,
                    "start": first_slot[0].strftime("%Y-%m-%dT%H:%M"),
                    "end": first_slot[1].strftime("%Y-%m-%dT%H:%M"),
                    "travel_minutes": 0}

    # Completed booking: cannot cancel, assign, or re-plan; detail hides all three.
    completed = new_booking(status=Booking.Status.COMPLETED)
    Assignment.objects.create(booking=completed, machine=machines[0], operator=operators[0], slot=first_slot)

    detail_html = office.get(reverse("bookings:detail", args=[completed.pk])).content.decode()
    assert "Cancel booking" not in detail_html
    assert "Assign machine and operator" not in detail_html
    assert "Re-plan" not in detail_html

    cancel_resp = office.post(reverse("bookings:cancel", args=[completed.pk]), follow=True)
    assert cancel_resp.status_code == 200
    assert "completed booking can&#x27;t be cancelled" in cancel_resp.content.decode().lower()
    completed.refresh_from_db()
    assert completed.status == Booking.Status.COMPLETED

    replan_resp = office.post(reverse("bookings:replan", args=[completed.pk]), follow=True)
    assert replan_resp.status_code == 200
    assert "completed booking" in replan_resp.content.decode().lower()
    assert completed.active_assignment is not None

    # Cancelled booking: cannot cancel or assign; detail hides Assign, Re-plan, Cancel.
    cancelled = new_booking(status=Booking.Status.CANCELLED)
    cancelled_html = office.get(reverse("bookings:detail", args=[cancelled.pk])).content.decode()
    assert "Cancel booking" not in cancelled_html
    assert "Assign machine and operator" not in cancelled_html

    assign_resp = office.post(reverse("bookings:assign", args=[cancelled.pk]), machine_data, follow=True)
    assert assign_resp.status_code == 200
    assert "cancelled booking" in assign_resp.content.decode().lower()
    cancelled.refresh_from_db()
    assert cancelled.status == Booking.Status.CANCELLED
    assert cancelled.active_assignment is None

    # Scheduled booking: detail shows Re-plan and Cancel, not Assign.
    scheduled = new_booking(status=Booking.Status.SCHEDULED)
    Assignment.objects.create(
        booking=scheduled, machine=machines[1], operator=operators[0],
        slot=(first_slot[0] + timedelta(days=1), first_slot[1] + timedelta(days=1)),
    )
    scheduled_html = office.get(reverse("bookings:detail", args=[scheduled.pk])).content.decode()
    assert "Re-plan" in scheduled_html
    assert "Cancel booking" in scheduled_html
    assert "Assign machine and operator" not in scheduled_html


# --- booking services for bot -----------------------------------------------


def _ist_today():
    return django_timezone.localdate(django_timezone.now(), django_timezone.get_default_timezone())


def test_create_booking_from_bot_happy_path(farmer, machine_type):
    Machine.objects.create(name="Seed drill 1", machine_type=machine_type)
    today = _ist_today()
    booking = create_booking_from_bot(
        farmer=farmer,
        machine_type=machine_type,
        village=farmer.village,
        area_value=Decimal("5.00"),
        area_unit=Booking.AreaUnit.BIGHA,
        preferred_from=today,
        preferred_to=today + timedelta(days=2),
        raw_message="5 bigha",
    )
    assert booking.source == Booking.Source.TELEGRAM_BUTTONS
    assert booking.status == Booking.Status.REQUESTED
    assert booking.area_acres == Decimal("3.10")
    assert booking.raw_message == "5 bigha"


def test_create_booking_from_bot_uses_configured_limits(farmer, machine_type):
    Machine.objects.create(name="Seed drill 1", machine_type=machine_type)
    TelegramBookingLimits.objects.update_or_create(pk=1, defaults={
        "max_area_acres": Decimal("3"), "max_advance_days": 2, "max_range_days": 1,
    })
    today = _ist_today()
    fields = {
        "farmer": farmer, "machine_type": machine_type, "village": farmer.village,
        "area_value": Decimal("3"), "area_unit": Booking.AreaUnit.ACRE,
        "preferred_from": today, "preferred_to": today,
    }
    for changes, error_field in (
        ({"area_value": Decimal("3.01")}, "area_value"),
        ({"preferred_from": today + timedelta(days=3), "preferred_to": today + timedelta(days=3)}, "preferred_from"),
        ({"preferred_to": today + timedelta(days=2)}, "preferred_to"),
    ):
        with pytest.raises(ValidationError) as exc:
            create_booking_from_bot(**(fields | changes))
        assert error_field in exc.value.message_dict
    assert create_booking_from_bot(**fields).area_acres == Decimal("3")


def test_create_booking_from_bot_validation_rules(farmer, machine_type):
    today = _ist_today()
    # No active machine of this type
    with pytest.raises(ValidationError):
        create_booking_from_bot(
            farmer=farmer, machine_type=machine_type, village=farmer.village,
            area_value=Decimal("2"), area_unit=Booking.AreaUnit.ACRE,
            preferred_from=today, preferred_to=today,
        )

    retired = Machine.objects.create(
        name="Old drill", machine_type=machine_type, status=Machine.Status.RETIRED,
    )
    with pytest.raises(ValidationError):
        create_booking_from_bot(
            farmer=farmer, machine_type=machine_type, village=farmer.village,
            area_value=Decimal("2"), area_unit=Booking.AreaUnit.ACRE,
            preferred_from=today, preferred_to=today,
        )

    retired.status = Machine.Status.AVAILABLE
    retired.save(update_fields=["status"])

    # Date before today
    with pytest.raises(ValidationError):
        create_booking_from_bot(
            farmer=farmer, machine_type=machine_type, village=farmer.village,
            area_value=Decimal("2"), area_unit=Booking.AreaUnit.ACRE,
            preferred_from=today - timedelta(days=1), preferred_to=today,
        )

    # More than 60 days ahead
    with pytest.raises(ValidationError):
        create_booking_from_bot(
            farmer=farmer, machine_type=machine_type, village=farmer.village,
            area_value=Decimal("2"), area_unit=Booking.AreaUnit.ACRE,
            preferred_from=today + timedelta(days=61), preferred_to=today + timedelta(days=61),
        )

    # preferred_to before preferred_from
    with pytest.raises(ValidationError):
        create_booking_from_bot(
            farmer=farmer, machine_type=machine_type, village=farmer.village,
            area_value=Decimal("2"), area_unit=Booking.AreaUnit.ACRE,
            preferred_from=today + timedelta(days=2), preferred_to=today + timedelta(days=1),
        )

    # Range > 14 days
    with pytest.raises(ValidationError):
        create_booking_from_bot(
            farmer=farmer, machine_type=machine_type, village=farmer.village,
            area_value=Decimal("2"), area_unit=Booking.AreaUnit.ACRE,
            preferred_from=today, preferred_to=today + timedelta(days=15),
        )

    # Area <= 0
    for bad_area in (Decimal("0"), Decimal("-2")):
        with pytest.raises(ValidationError):
            create_booking_from_bot(
                farmer=farmer, machine_type=machine_type, village=farmer.village,
                area_value=bad_area, area_unit=Booking.AreaUnit.ACRE,
                preferred_from=today, preferred_to=today,
            )

    # Area > 200 acres-equivalent (both Acre and Bigha)
    with pytest.raises(ValidationError):
        create_booking_from_bot(
            farmer=farmer, machine_type=machine_type, village=farmer.village,
            area_value=Decimal("200.01"), area_unit=Booking.AreaUnit.ACRE,
            preferred_from=today, preferred_to=today,
        )
    with pytest.raises(ValidationError):
        create_booking_from_bot(
            farmer=farmer, machine_type=machine_type, village=farmer.village,
            area_value=Decimal("325"), area_unit=Booking.AreaUnit.BIGHA,
            preferred_from=today, preferred_to=today,
        )


def test_farmer_bookings_ordering_and_summary_text(farmer, machine_type, new_booking, calendars):
    machines, operators, first_slot, _ = calendars
    b_cancelled_old = new_booking(status=Booking.Status.CANCELLED)
    b_active_old = new_booking(status=Booking.Status.REQUESTED)
    b_cancelled_new = new_booking(status=Booking.Status.CANCELLED)
    b_scheduled = new_booking(status=Booking.Status.SCHEDULED)
    Assignment.objects.create(
        booking=b_scheduled, machine=machines[0], operator=operators[0], slot=first_slot,
    )

    ordered = farmer_bookings(farmer, limit=5)
    assert ordered == [b_scheduled, b_active_old, b_cancelled_new, b_cancelled_old]

    hi_summary = booking_summary_text(ordered[0], "hi")
    en_summary = booking_summary_text(ordered[0], "en")
    assert "\n" not in hi_summary and "\n" not in en_summary
    assert "तय" in hi_summary
    assert machines[0].name in hi_summary and operators[0].name in hi_summary
    assert "Scheduled" in en_summary
    assert "1 acres" in en_summary and "1 एकड़" in hi_summary


def test_farmer_cancel_booking_ownership_and_status_checks(farmer, new_booking):
    other = Farmer.objects.create(name="Other Farmer", phone="9000000099", village=farmer.village)
    own_requested = new_booking(status=Booking.Status.REQUESTED)
    own_queued = new_booking(status=Booking.Status.QUEUED)
    own_scheduled = new_booking(status=Booking.Status.SCHEDULED)
    other_booking = new_booking(farmer=other, status=Booking.Status.REQUESTED)

    farmer_cancel_booking(farmer, own_requested)
    farmer_cancel_booking(farmer, own_queued)
    own_requested.refresh_from_db()
    own_queued.refresh_from_db()
    assert own_requested.status == Booking.Status.CANCELLED
    assert own_queued.status == Booking.Status.CANCELLED
    assert not NotificationLog.objects.exists()

    with pytest.raises(ValidationError):
        farmer_cancel_booking(farmer, other_booking)
    other_booking.refresh_from_db()
    assert other_booking.status == Booking.Status.REQUESTED

    with pytest.raises(InvalidTransition):
        farmer_cancel_booking(farmer, own_scheduled)
    own_scheduled.refresh_from_db()
    assert own_scheduled.status == Booking.Status.SCHEDULED


def assign_on(machine, operator, booking, start, end, travel=0, active=True):
    return Assignment.objects.create(
        booking=booking, machine=machine, operator=operator,
        slot=DateTimeTZRange(start, end), travel_minutes=travel, is_active=active,
    )


def at(hour, minute=0):
    return datetime(2026, 7, 1, hour, minute, tzinfo=timezone.utc)


def test_new_travel_cannot_reach_back_into_previous_job_on_same_machine(new_booking, calendars):
    machines, operators, _, _ = calendars
    assign_on(machines[0], operators[0], new_booking(), at(9), at(12))
    with pytest.raises(IntegrityError, match="no_machine_double_booking"), transaction.atomic():
        assign_on(machines[0], operators[1], new_booking(), at(12), at(15), travel=30)


def test_existing_travel_blocks_a_job_ending_inside_it(new_booking, calendars):
    machines, operators, _, _ = calendars
    assign_on(machines[0], operators[0], new_booking(), at(12), at(15), travel=30)
    with pytest.raises(IntegrityError, match="no_machine_double_booking"), transaction.atomic():
        assign_on(machines[0], operators[1], new_booking(), at(9), at(11, 45))
    # Ending exactly when the travel starts is back-to-back, not a clash.
    assert assign_on(machines[0], operators[1], new_booking(), at(9), at(11, 30)).is_active


def test_travel_gap_that_fits_is_allowed(new_booking, calendars):
    machines, operators, _, _ = calendars
    assign_on(machines[0], operators[0], new_booking(), at(9), at(12))
    assert assign_on(machines[0], operators[1], new_booking(), at(12, 30), at(15), travel=30).is_active


def test_inactive_assignment_with_travel_does_not_block(new_booking, calendars):
    machines, operators, _, _ = calendars
    assign_on(machines[0], operators[0], new_booking(), at(12), at(15), travel=30, active=False)
    assert assign_on(machines[0], operators[1], new_booking(), at(9), at(12)).is_active


def test_other_machine_with_same_times_and_travel_is_allowed(new_booking, calendars):
    machines, operators, _, _ = calendars
    assign_on(machines[0], operators[0], new_booking(), at(9), at(12))
    assert assign_on(machines[1], operators[1], new_booking(), at(12), at(15), travel=30).is_active


def test_completed_slot_with_inclusive_bounds_keeps_its_bounds_in_occupancy(new_booking, calendars):
    machines, operators, _, _ = calendars
    Assignment.objects.create(
        booking=new_booking(), machine=machines[0], operator=operators[0],
        slot=DateTimeTZRange(at(9), at(12), "[]"), travel_minutes=0,
    )
    # [9,12] includes 12:00 itself, so a job starting at 12:00 clashes.
    with pytest.raises(IntegrityError, match="no_machine_double_booking"), transaction.atomic():
        assign_on(machines[0], operators[1], new_booking(), at(12), at(15))


def test_integrity_error_handler_explains_travel_only_clash(new_booking, calendars):
    from types import SimpleNamespace

    from bookings.views import handle_assignment_integrity_error

    machines, operators, _, _ = calendars
    assign_on(machines[0], operators[0], new_booking(), at(9), at(12))
    booking = new_booking()
    with pytest.raises(IntegrityError) as caught, transaction.atomic():
        assign_on(machines[0], operators[1], booking, at(12), at(15), travel=30)
    errors = []
    form = SimpleNamespace(
        cleaned_data={"machine": machines[0], "operator": operators[1], "start": at(12), "end": at(15), "travel_minutes": 30},
        instance=Assignment(booking=booking, slot=DateTimeTZRange(at(12), at(15))),
        add_error=lambda field, message: errors.append((field, message)),
    )
    assert handle_assignment_integrity_error(form, caught.value) == "machine"
    assert errors and errors[0][0] == "machine"
    assert "Pick another time or travel." in errors[0][1]
