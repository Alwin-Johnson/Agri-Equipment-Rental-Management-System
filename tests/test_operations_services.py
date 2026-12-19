from datetime import datetime, timedelta
from decimal import Decimal
from io import BytesIO

import pytest
from django.core.exceptions import ValidationError
from django.db.backends.postgresql.psycopg_any import DateTimeTZRange
from django.utils import timezone
from PIL import Image

from billing.models import Bill, BillLine
from billing.services import create_bill_for_job
from bookings.models import Assignment, Booking, BookingGroup
from core.models import Farmer, Machine, MachineType, Operator
from operations.models import Breakdown, Job
from operations.services import complete_job, report_breakdown, start_job


def _tiny_jpeg() -> bytes:
    buf = BytesIO()
    Image.new("RGB", (2, 2), color="green").save(buf, format="JPEG")
    return buf.getvalue()


@pytest.fixture
def scheduled_assignment(farmer, machine_type):
    machine = Machine.objects.create(name="Machine 1", machine_type=machine_type)
    operator = Operator.objects.create(name="Ravi", phone="9000000010", hourly_pay=Decimal("250"))
    today = timezone.localdate(timezone.now(), timezone.get_default_timezone())
    booking = Booking.objects.create(
        farmer=farmer,
        machine_type=machine_type,
        village=farmer.village,
        area_value=Decimal("4.00"),
        area_unit=Booking.AreaUnit.ACRE,
        preferred_from=today,
        preferred_to=today,
        status=Booking.Status.SCHEDULED,
    )
    start = timezone.now().replace(minute=0, second=0, microsecond=0)
    return Assignment.objects.create(
        booking=booking,
        machine=machine,
        operator=operator,
        slot=DateTimeTZRange(start, start + timedelta(hours=2)),
    )


def test_start_job_creates_job_with_photo_and_transitions_booking(scheduled_assignment):
    job = start_job(scheduled_assignment, Decimal("120.5"), photo=_tiny_jpeg())

    scheduled_assignment.booking.refresh_from_db()
    assert scheduled_assignment.booking.status == Booking.Status.IN_PROGRESS
    assert job.start_hour_meter == Decimal("120.50")
    assert job.started_at is not None
    assert job.start_photo.name

    with pytest.raises(ValidationError):
        start_job(scheduled_assignment, Decimal("121.0"))


def test_start_job_rejects_negative_reading(scheduled_assignment):
    with pytest.raises(ValidationError):
        start_job(scheduled_assignment, Decimal("-1"))


def test_complete_job_validates_reading_and_creates_one_bill_idempotently(scheduled_assignment):
    job = start_job(scheduled_assignment, Decimal("100.00"))

    with pytest.raises(ValidationError):
        complete_job(job, Decimal("99.50"), Decimal("4.00"))
    with pytest.raises(ValidationError):
        complete_job(job, Decimal("102.00"), Decimal("0"))

    completed = complete_job(job, Decimal("103.50"), Decimal("4.00"), photo=_tiny_jpeg())
    scheduled_assignment.booking.refresh_from_db()
    assert scheduled_assignment.booking.status == Booking.Status.COMPLETED
    assert completed.ended_at is not None
    assert completed.end_photo.name

    bill = create_bill_for_job(completed)
    bill_again = create_bill_for_job(completed)
    assert bill.pk == bill_again.pk
    assert Bill.objects.count() == 1
    assert bill.status == Bill.Status.ISSUED
    assert bill.due_date == bill.issued_on + timedelta(days=7)
    line = BillLine.objects.get(bill=bill)
    assert line.quantity == Decimal("4.00")
    assert line.unit == BillLine.Unit.ACRE
    assert line.rate == Decimal("500.00")
    assert line.amount == Decimal("2000.00")


def test_complete_job_raises_machine_engine_hours(scheduled_assignment):
    machine = scheduled_assignment.machine
    machine.engine_hours = Decimal("50.00")
    machine.save(update_fields=["engine_hours"])

    job = start_job(scheduled_assignment, Decimal("100.00"))
    complete_job(job, Decimal("103.50"), Decimal("4.00"))

    machine.refresh_from_db()
    assert machine.engine_hours == Decimal("103.50")


def test_complete_job_does_not_lower_machine_engine_hours(scheduled_assignment):
    machine = scheduled_assignment.machine
    machine.engine_hours = Decimal("500.00")
    machine.save(update_fields=["engine_hours"])

    job = start_job(scheduled_assignment, Decimal("100.00"))
    complete_job(job, Decimal("103.50"), Decimal("4.00"))

    machine.refresh_from_db()
    assert machine.engine_hours == Decimal("500.00")


@pytest.mark.parametrize(
    ("billing_unit", "rate", "expected_unit", "expected_qty"),
    [
        (MachineType.BillingUnit.HOUR, Decimal("1000.00"), BillLine.Unit.HOUR, Decimal("3.50")),
        (MachineType.BillingUnit.ACRE, Decimal("900.00"), BillLine.Unit.ACRE, Decimal("6.00")),
        (MachineType.BillingUnit.DAY, Decimal("2500.00"), BillLine.Unit.DAY, Decimal("2.00")),
    ],
)
def test_create_bill_for_job_quantities_by_unit_and_group_rate(
    farmer, billing_unit, rate, expected_unit, expected_qty
):
    mt = MachineType.objects.create(
        name=f"MT-{billing_unit}",
        code=f"mt-{billing_unit.lower()}",
        billing_unit=billing_unit,
        rate=rate,
    )
    machine = Machine.objects.create(name=f"M-{billing_unit}", machine_type=mt)
    operator = Operator.objects.create(name="Op", phone="9000000019", hourly_pay=Decimal("200"))
    sarpanch = Farmer.objects.create(
        name="Sarpanch", phone="9000000029", village=farmer.village, is_sarpanch=True,
    )
    group = BookingGroup.objects.create(
        sarpanch=sarpanch, village=farmer.village, agreed_rate=rate - Decimal("100.00"),
    )
    tz = timezone.get_default_timezone()
    start = datetime(2026, 12, 18, 9, 0, tzinfo=tz)
    end = datetime(2026, 12, 19, 17, 0, tzinfo=tz)
    booking = Booking.objects.create(
        farmer=farmer,
        machine_type=mt,
        village=farmer.village,
        group=group,
        area_value=Decimal("6.00"),
        area_unit=Booking.AreaUnit.ACRE,
        preferred_from=start.date(),
        preferred_to=end.date(),
        status=Booking.Status.COMPLETED,
    )
    assignment = Assignment.objects.create(
        booking=booking, machine=machine, operator=operator, slot=DateTimeTZRange(start, end),
    )
    job = Job.objects.create(
        assignment=assignment,
        started_at=start,
        ended_at=end,
        start_hour_meter=Decimal("50.00"),
        end_hour_meter=Decimal("53.50"),
        acres_covered=Decimal("6.00"),
    )

    bill = create_bill_for_job(job)
    line = bill.lines.get()
    assert line.unit == expected_unit
    assert line.quantity == expected_qty
    assert line.rate == group.agreed_rate


def test_report_breakdown_marks_machine_broken_and_validates(machine_type):
    machine = Machine.objects.create(name="Tractor 5", machine_type=machine_type)
    operator = Operator.objects.create(name="Op", phone="9000000039", hourly_pay=Decimal("200"))

    with pytest.raises(ValidationError):
        report_breakdown(machine, "   ", reported_by=operator)

    bd = report_breakdown(machine, "Clutch cable snapped", reported_by=operator)
    machine.refresh_from_db()
    assert bd.reported_by == operator
    assert machine.status == Machine.Status.BROKEN
    assert Breakdown.objects.get() == bd
