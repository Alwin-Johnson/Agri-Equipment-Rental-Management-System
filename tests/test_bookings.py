from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from django.db import IntegrityError, transaction

from bookings.models import Assignment, Booking
from core.models import Machine, Operator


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
