"""Service functions for billing completed jobs."""

from datetime import timedelta
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from core.models import MachineType
from operations.models import Job
from .delivery import schedule_bill_delivery
from .models import Bill, BillLine

BILL_DUE_DAYS = 7


def get_bill_for_job(job: Job) -> Bill | None:
    """Return the existing bill for a job, if one has been issued."""
    line = BillLine.objects.select_related("bill").filter(job=job).first()
    return line.bill if line is not None else None


def create_bill_for_job(job: Job) -> Bill:
    """Create and issue a bill for a completed job, or return its existing bill."""
    tz = timezone.get_default_timezone()

    with transaction.atomic():
        Job.objects.select_for_update().get(pk=job.pk)
        locked_job = Job.objects.select_related(
            "assignment__booking__farmer",
            "assignment__booking__machine_type",
            "assignment__booking__group",
        ).get(pk=job.pk)

        existing = get_bill_for_job(locked_job)
        if existing is not None:
            return existing

        if locked_job.started_at is None or locked_job.ended_at is None:
            raise ValidationError("The job must be completed before billing.")

        booking = locked_job.assignment.booking
        machine_type = booking.machine_type
        unit = machine_type.billing_unit

        if unit == MachineType.BillingUnit.HOUR:
            if locked_job.hours_worked is None:
                raise ValidationError("Start and end meter readings are required for hourly billing.")
            quantity = locked_job.billable_hours
            bill_unit = BillLine.Unit.HOUR
        elif unit == MachineType.BillingUnit.ACRE:
            if locked_job.acres_covered is None:
                raise ValidationError("Acres covered is required for per-acre billing.")
            quantity = locked_job.acres_covered
            bill_unit = BillLine.Unit.ACRE
        else:
            start_day = timezone.localtime(locked_job.started_at, tz).date()
            end_day = timezone.localtime(locked_job.ended_at, tz).date()
            days = max(1, (end_day - start_day).days + 1)
            quantity = Decimal(days)
            bill_unit = BillLine.Unit.DAY

        rate = (
            booking.group.agreed_rate
            if booking.group_id and booking.group.agreed_rate is not None
            else machine_type.rate
        )
        today = timezone.localdate(timezone.now(), tz)
        bill = Bill.objects.create(
            farmer=booking.farmer,
            issued_on=today,
            due_date=today + timedelta(days=BILL_DUE_DAYS),
            status=Bill.Status.ISSUED,
        )
        BillLine.objects.create(
            bill=bill,
            job=locked_job,
            description=f"{machine_type.name} hire",
            quantity=quantity,
            unit=bill_unit,
            rate=rate,
        )
        schedule_bill_delivery(bill)
        return bill
