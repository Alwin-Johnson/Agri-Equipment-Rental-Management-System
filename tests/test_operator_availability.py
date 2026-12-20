from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.db.backends.postgresql.psycopg_any import DateTimeTZRange

from bookings.assign_options import assign_options
from bookings.groups import assign_group
from bookings.models import Assignment, Booking, BookingGroup
from bookings.replan import ReplanChoice, apply_replan
from bookings.scheduler import propose
from bookings.scheduling import clash_suggestions, operator_busy_clash
from core.models import District, Farmer, Machine, MachineType, Operator, OperatorUnavailability, Village


IST = ZoneInfo("Asia/Kolkata")
DAY = date(2026, 7, 1)
NOW = datetime(2026, 6, 30, 22, 0, tzinfo=IST)


def at(hour, minute=0, day=DAY):
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=IST)


@pytest.fixture
def setup_data(db):
    district = District.objects.create(name="Indore", bigha_to_acre=Decimal("0.6198"))
    village = Village.objects.create(name="Simrol", district=district, lat=Decimal("22.5189"), lng=Decimal("75.9237"))
    machine_type = MachineType.objects.create(
        name="Tractor", code="tractor", billing_unit=MachineType.BillingUnit.HOUR, rate=Decimal("1000"),
    )
    machine = Machine.objects.create(machine_type=machine_type, name="Tractor 1", base_village=village)
    op1 = Operator.objects.create(name="Ramesh", phone="9000000001", hourly_pay=Decimal("150"))
    op2 = Operator.objects.create(name="Suresh", phone="9000000002", hourly_pay=Decimal("150"))
    op1.can_operate.add(machine_type)
    op2.can_operate.add(machine_type)
    farmer = Farmer.objects.create(name="Kisan", phone="9111111111", village=village)
    return district, village, machine_type, machine, op1, op2, farmer


def make_booking(farmer, village, machine_type, day=DAY, days=2):
    return Booking.objects.create(
        farmer=farmer,
        village=village,
        machine_type=machine_type,
        area_value=Decimal("2"),
        area_unit=Booking.AreaUnit.ACRE,
        preferred_from=day,
        preferred_to=day + timedelta(days=days),
    )


def test_unavailability_end_before_start_rejected(setup_data):
    _, _, _, _, op1, _, _ = setup_data
    leave = OperatorUnavailability(operator=op1, start_date=DAY + timedelta(days=1), end_date=DAY)
    with pytest.raises(ValidationError):
        leave.full_clean()
    with pytest.raises(IntegrityError):
        OperatorUnavailability.objects.create(operator=op1, start_date=DAY + timedelta(days=1), end_date=DAY)


def test_operator_busy_clash_respects_leave_and_midnight_boundary(setup_data):
    _, _, _, _, op1, _, _ = setup_data
    OperatorUnavailability.objects.create(operator=op1, start_date=DAY, end_date=DAY, reason="Medical leave")

    clash = operator_busy_clash(op1, at(9), at(11))
    assert clash is not None
    assert clash.unavailability is not None
    assert clash.unavailability.reason == "Medical leave"

    # Back-to-back at midnight before or after the leave day does not overlap.
    assert operator_busy_clash(op1, at(22, day=DAY - timedelta(days=1)), at(0, day=DAY)) is None
    assert operator_busy_clash(op1, at(0, day=DAY + timedelta(days=1)), at(2, day=DAY + timedelta(days=1))) is None


def test_assign_options_excludes_operator_on_leave(setup_data):
    _, village, machine_type, _, op1, op2, farmer = setup_data
    booking = make_booking(farmer, village, machine_type)
    OperatorUnavailability.objects.create(operator=op1, start_date=DAY, end_date=DAY + timedelta(days=1))

    _, operator_options = assign_options(
        booking, at(8), at(10),
        Machine.objects.filter(machine_type=machine_type),
        Operator.objects.filter(is_active=True, can_operate=machine_type),
    )
    assert [opt.item for opt in operator_options] == [op2]

    # Outside leave dates, both are offered.
    _, after_leave = assign_options(
        booking, at(8, day=DAY + timedelta(days=2)), at(10, day=DAY + timedelta(days=2)),
        Machine.objects.filter(machine_type=machine_type),
        Operator.objects.filter(is_active=True, can_operate=machine_type),
    )
    assert {opt.item for opt in after_leave} == {op1, op2}


def test_scheduler_propose_skips_operator_leave(setup_data):
    _, village, machine_type, _, op1, op2, farmer = setup_data
    booking = make_booking(farmer, village, machine_type)
    # op1 is alphabetically before op2; putting op1 on leave on DAY means propose picks op2 on DAY.
    OperatorUnavailability.objects.create(operator=op1, start_date=DAY, end_date=DAY)

    proposal = propose(booking, now=NOW)
    assert proposal is not None
    assert proposal.operator == op2
    assert proposal.start == at(6)

    # If op2 is also on leave on DAY, propose moves to DAY + 1.
    OperatorUnavailability.objects.create(operator=op2, start_date=DAY, end_date=DAY)
    proposal = propose(booking, now=NOW)
    assert proposal is not None
    assert proposal.start == at(6, day=DAY + timedelta(days=1))


def test_clash_suggestions_skips_leave_dates_and_unavailable_operators(setup_data):
    _, village, machine_type, machine, op1, op2, _ = setup_data
    leave = OperatorUnavailability.objects.create(operator=op1, start_date=DAY, end_date=DAY)

    alternatives = clash_suggestions(
        machine, op1, at(8), at(10), 0,
        [machine], [op1, op2], [], unavailabilities=[leave],
    )
    # Should suggest next day for op1, and op2 for today's slot.
    assert any(alt.operator == op1 and alt.start.date() == DAY + timedelta(days=1) for alt in alternatives)
    assert any(alt.operator == op2 and alt.start == at(8) for alt in alternatives)


def test_assign_group_blocks_operator_on_leave(setup_data):
    _, village, machine_type, machine, op1, _, farmer = setup_data
    group = BookingGroup.objects.create(name="Group 1", sarpanch=farmer, village=village, machine_type=machine_type)
    booking = make_booking(farmer, village, machine_type)
    booking.group = group
    booking.save(update_fields=["group"])

    OperatorUnavailability.objects.create(operator=op1, start_date=DAY, end_date=DAY, reason="Family event")
    with pytest.raises(ValidationError, match="unavailable"):
        assign_group(group, machine=machine, operator=op1, start=at(8), travel_minutes=0)


def test_replan_blocks_operator_on_leave(setup_data):
    _, village, machine_type, machine, op1, op2, farmer = setup_data
    machine2 = Machine.objects.create(machine_type=machine_type, name="Tractor 2", base_village=village)
    booking = make_booking(farmer, village, machine_type)
    booking.status = Booking.Status.SCHEDULED
    booking.save(update_fields=["status"])
    Assignment.objects.create(
        booking=booking, machine=machine, operator=op2, slot=DateTimeTZRange(at(8), at(10)),
    )
    OperatorUnavailability.objects.create(operator=op1, start_date=DAY, end_date=DAY)

    results = apply_replan(
        machine,
        None,
        [ReplanChoice(booking_id=booking.pk, machine_id=machine2.pk, operator_id=op1.pk, start=at(8), end=at(10))],
    )
    assert len(results) == 1
    assert results[0].outcome == "failed"
    assert "unavailable" in results[0].detail
