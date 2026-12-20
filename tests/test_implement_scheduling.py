from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.db.backends.postgresql.psycopg_any import DateTimeTZRange

from bookings.assign_options import assign_options
from bookings.groups import assign_group
from bookings.models import Assignment, Booking, BookingGroup, MachineReservation, deactivate_assignments
from bookings.replan import ReplanChoice, affected_bookings, apply_replan, preview_replan
from bookings.scheduler import propose
from bookings.travel import machine_busy_clash
from core.models import District, Farmer, Machine, MachineType, Operator, Village


IST = ZoneInfo("Asia/Kolkata")
DAY = date(2026, 7, 1)
NOW = datetime(2026, 6, 30, 22, 0, tzinfo=IST)


def at(hour, minute=0, day=DAY):
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=IST)


@pytest.fixture
def fleet(db):
    district = District.objects.create(name="Indore", bigha_to_acre=Decimal("0.6198"))
    village = Village.objects.create(name="Simrol", district=district, lat=Decimal("22.5189"), lng=Decimal("75.9237"))
    tractor_type = MachineType.objects.create(
        name="Tractor", code="tractor", billing_unit=MachineType.BillingUnit.HOUR, rate=Decimal("1000"),
    )
    drill_type = MachineType.objects.create(
        name="Seed drill", code="seed-drill", billing_unit=MachineType.BillingUnit.ACRE, rate=Decimal("900"),
        requires_machine_type=tractor_type,
    )
    t1 = Machine.objects.create(machine_type=tractor_type, name="Tractor 1", base_village=village)
    t2 = Machine.objects.create(machine_type=tractor_type, name="Tractor 2", base_village=village)
    drill1 = Machine.objects.create(machine_type=drill_type, name="Seed drill 1", base_village=village)
    op1 = Operator.objects.create(name="Ramesh", phone="9000000001", hourly_pay=Decimal("150"))
    op2 = Operator.objects.create(name="Suresh", phone="9000000002", hourly_pay=Decimal("150"))
    op1.can_operate.add(tractor_type, drill_type)
    op2.can_operate.add(tractor_type, drill_type)
    farmer = Farmer.objects.create(name="Kisan", phone="9111111111", village=village)
    return village, tractor_type, drill_type, t1, t2, drill1, op1, op2, farmer


def make_booking(farmer, village, machine_type, day=DAY):
    return Booking.objects.create(
        farmer=farmer, village=village, machine_type=machine_type,
        area_value=Decimal("2"), area_unit=Booking.AreaUnit.ACRE,
        preferred_from=day, preferred_to=day + timedelta(days=1),
    )


def test_machine_type_cannot_require_itself(fleet):
    _, tractor_type, *_ = fleet
    tractor_type.requires_machine_type = tractor_type
    with pytest.raises(ValidationError):
        tractor_type.full_clean()


def test_db_constraint_prevents_overlapping_tractor_and_implement_reservations(fleet):
    village, tractor_type, drill_type, t1, _, drill1, op1, op2, farmer = fleet
    b1 = make_booking(farmer, village, drill_type)
    b2 = make_booking(farmer, village, tractor_type)

    a1 = Assignment.objects.create(
        booking=b1, machine=drill1, companion_machine=t1, operator=op1, slot=DateTimeTZRange(at(8), at(10)),
    )
    assert MachineReservation.objects.filter(assignment=a1, is_active=True).count() == 2

    # t1 cannot be reserved as a primary machine at the same time.
    with pytest.raises(IntegrityError):
        Assignment.objects.create(
            booking=b2, machine=t1, operator=op2, slot=DateTimeTZRange(at(9), at(11)),
        )

    # Deactivating frees both drill1 and t1.
    deactivate_assignments(Assignment.objects.filter(pk=a1.pk))
    assert machine_busy_clash(t1, at(9), at(11), 0) is None


def test_assign_options_excludes_busy_companion_tractor(fleet):
    village, tractor_type, drill_type, t1, t2, drill1, op1, op2, farmer = fleet
    b_tractor = make_booking(farmer, village, tractor_type)
    Assignment.objects.create(
        booking=b_tractor, machine=t1, operator=op1, slot=DateTimeTZRange(at(8), at(10)),
    )

    b_drill = make_booking(farmer, village, drill_type)
    machines, operators, companions = assign_options(
        b_drill, at(8), at(10),
        Machine.objects.filter(machine_type=drill_type),
        Operator.objects.filter(is_active=True, can_operate=drill_type),
        companion_machines=Machine.objects.filter(machine_type=tractor_type),
    )
    assert [m.item for m in machines] == [drill1]
    assert [o.item for o in operators] == [op2]
    assert [c.item for c in companions] == [t2]


def test_scheduler_propose_reserves_free_companion_tractor(fleet):
    village, tractor_type, drill_type, t1, t2, drill1, op1, op2, farmer = fleet
    b_tractor = make_booking(farmer, village, tractor_type)
    Assignment.objects.create(
        booking=b_tractor, machine=t1, operator=op1, slot=DateTimeTZRange(at(6), at(8)),
    )

    b_drill = make_booking(farmer, village, drill_type)
    proposal = propose(b_drill, now=NOW)
    assert proposal is not None
    assert proposal.machine == drill1
    assert proposal.companion_machine == t2
    assert proposal.operator == op2
    assert proposal.start == at(6)


def test_assign_group_reserves_companion_tractor_and_blocks_if_busy(fleet):
    village, tractor_type, drill_type, t1, t2, drill1, op1, op2, farmer = fleet
    group = BookingGroup.objects.create(name="Group 1", sarpanch=farmer, village=village, machine_type=drill_type)
    b1 = make_booking(farmer, village, drill_type)
    b1.group = group
    b1.save(update_fields=["group"])

    # Missing companion raises ValidationError.
    with pytest.raises(ValidationError, match="companion"):
        assign_group(group, machine=drill1, operator=op1, start=at(8), travel_minutes=0)

    # Busy companion raises ValidationError.
    other = make_booking(farmer, village, tractor_type)
    Assignment.objects.create(booking=other, machine=t1, operator=op2, slot=DateTimeTZRange(at(8), at(10)))
    with pytest.raises(ValidationError, match="booked"):
        assign_group(group, machine=drill1, companion_machine=t1, operator=op1, start=at(8), travel_minutes=0)

    # Free companion t2 succeeds and reserves both.
    created = assign_group(group, machine=drill1, companion_machine=t2, operator=op1, start=at(8), travel_minutes=0)
    assert len(created) == 1
    assert created[0].companion_machine == t2
    assert machine_busy_clash(t2, at(8), at(10), 0) is not None


def test_replan_when_companion_tractor_breaks_down(fleet):
    village, tractor_type, drill_type, t1, t2, drill1, op1, op2, farmer = fleet
    b_drill = make_booking(farmer, village, drill_type)
    b_drill.status = Booking.Status.SCHEDULED
    b_drill.save(update_fields=["status"])
    Assignment.objects.create(
        booking=b_drill, machine=drill1, companion_machine=t1, operator=op1, slot=DateTimeTZRange(at(8), at(10)),
    )

    t1.status = Machine.Status.BROKEN
    t1.save(update_fields=["status"])

    assert affected_bookings(t1, now=NOW) == [b_drill]
    rows = preview_replan(t1, now=NOW)
    assert len(rows) == 1
    assert rows[0].proposal is not None
    assert rows[0].proposal.machine == drill1
    assert rows[0].proposal.companion_machine == t2

    results = apply_replan(
        t1, None,
        [ReplanChoice(
            booking_id=b_drill.pk, machine_id=drill1.pk, companion_machine_id=t2.pk,
            operator_id=op1.pk, start=at(8), end=at(10),
        )],
        now=NOW,
    )
    assert len(results) == 1
    assert results[0].outcome == "moved"
    assert results[0].assignment.companion_machine == t2
