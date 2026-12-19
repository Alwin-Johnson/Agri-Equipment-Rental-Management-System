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
from operations.models import Breakdown, DieselFill, Job, Tool
from operations.services import complete_job, record_diesel_fill, report_breakdown, set_job_location, start_job
from operations.tool_services import checkout_tool, return_preview, return_tool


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


def test_complete_job_frees_rest_of_slot_for_machine_and_operator(scheduled_assignment):
    planned_end = scheduled_assignment.slot.upper
    job = complete_job(start_job(scheduled_assignment, Decimal("100.00")), Decimal("101.00"), Decimal("4.00"))

    scheduled_assignment.refresh_from_db()
    assert scheduled_assignment.is_active
    assert scheduled_assignment.slot.lower < scheduled_assignment.slot.upper == job.ended_at

    other = Booking.objects.create(
        farmer=scheduled_assignment.booking.farmer, machine_type=scheduled_assignment.booking.machine_type,
        village=scheduled_assignment.booking.village, area_value=Decimal("1.00"), area_unit=Booking.AreaUnit.ACRE,
        preferred_from=scheduled_assignment.booking.preferred_from,
        preferred_to=scheduled_assignment.booking.preferred_to, status=Booking.Status.SCHEDULED,
    )
    freed = Assignment.objects.create(
        booking=other, machine=scheduled_assignment.machine, operator=scheduled_assignment.operator,
        slot=DateTimeTZRange(job.ended_at + timedelta(minutes=1), planned_end),
    )
    assert freed.pk


def test_complete_job_before_planned_start_keeps_slot_non_empty(scheduled_assignment):
    lower = timezone.now() + timedelta(hours=3)
    scheduled_assignment.slot = DateTimeTZRange(lower, lower + timedelta(hours=2))
    scheduled_assignment.save(update_fields=["slot"])

    complete_job(start_job(scheduled_assignment, Decimal("100.00")), Decimal("101.00"), Decimal("4.00"))

    scheduled_assignment.refresh_from_db()
    assert scheduled_assignment.slot.lower == scheduled_assignment.slot.upper == lower
    assert not scheduled_assignment.slot.isempty


def test_complete_job_raises_machine_engine_hours(scheduled_assignment):
    machine = scheduled_assignment.machine
    machine.engine_hours = Decimal("50.00")
    machine.save(update_fields=["engine_hours"])

    job = start_job(scheduled_assignment, Decimal("100.00"))
    complete_job(job, Decimal("103.50"), Decimal("4.00"))

    machine.refresh_from_db()
    assert machine.engine_hours == Decimal("103.50")


def test_hourly_stoppage_deducted_without_changing_meter(scheduled_assignment):
    machine_type = scheduled_assignment.machine.machine_type
    machine_type.billing_unit = MachineType.BillingUnit.HOUR
    machine_type.save(update_fields=["billing_unit"])
    job = start_job(scheduled_assignment, Decimal("100"))
    set_job_location(job, "22.1234567", "75.1234567")
    with pytest.raises(ValidationError):
        complete_job(job, Decimal("103"), Decimal("4"), stoppage_minutes=181)
    completed = complete_job(job, Decimal("103"), Decimal("4"), field_photo=_tiny_jpeg(), stoppage_minutes=30)
    assert completed.hours_worked == Decimal("3")
    assert completed.billable_hours == Decimal("2.50")
    assert completed.field_photo.name and completed.stoppage_minutes == 30
    assert create_bill_for_job(completed).lines.get().quantity == Decimal("2.50")
    with pytest.raises(ValidationError):
        set_job_location(completed, "22", "75")


def test_diesel_rechecks_operator_assignment(scheduled_assignment):
    job = start_job(scheduled_assignment, Decimal("100"))
    args = dict(machine=scheduled_assignment.machine, litres=Decimal("5"), cost=Decimal("100"), filled_at=timezone.now(), job=job)
    operator = scheduled_assignment.operator
    fill = record_diesel_fill(**args, operator=operator)
    assert fill.job_id == job.pk
    other = Operator.objects.create(name="Other", phone="9000000012", hourly_pay=Decimal("250"))
    with pytest.raises(ValidationError):
        record_diesel_fill(**args, operator=other)
    assert DieselFill.objects.count() == 1


def test_tool_return_keeps_checkout_rate_and_charges_late_surcharge(farmer):
    tool = Tool.objects.create(name="Pump", kind=Tool.Kind.PUMP, daily_rate=Decimal("100"), deposit=Decimal("500"))
    today = timezone.localdate()
    checkout = checkout_tool(tool=tool, farmer=farmer, due_back=today - timedelta(days=1), checked_out_at=timezone.now() - timedelta(days=2))
    tool.daily_rate = Decimal("200")
    tool.save(update_fields=["daily_rate"])
    preview = return_preview(checkout, damage_deduction=Decimal("50"))
    assert preview["daily_rate"] == Decimal("100")
    assert preview["rental_amount"] == Decimal("300") and preview["late_amount"] == Decimal("100")
    assert preview["refundable"] == Decimal("450")
    returned, bill = return_tool(checkout=checkout, damage_deduction=Decimal("50"), returned_at=preview["returned_at"])
    # #48: a calculated refund is not a cash movement, so nothing is stored as refunded.
    assert returned.deposit_refunded == Decimal("0")
    assert bill.balance == Decimal("400")
    with pytest.raises(ValidationError):
        return_tool(checkout=checkout)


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
