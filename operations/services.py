"""Service functions for field job execution and machine breakdowns."""

from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.db import transaction
from django.utils import timezone

from billing.services import create_bill_for_job
from bookings.models import Assignment, Booking
from bookings.status import InvalidTransition, transition
from core.models import Machine, Operator
from .models import Breakdown, Job


def _to_decimal(value, label: str) -> Decimal:
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValidationError(f"Enter a valid {label}.") from exc
    if not dec.is_finite():
        raise ValidationError(f"Enter a valid {label}.")
    return dec


def _attach_photo(field, photo, prefix: str, pk: int) -> None:
    if not photo:
        return
    if isinstance(photo, (bytes, bytearray)):
        field.save(f"{prefix}-{pk}.jpg", ContentFile(bytes(photo)), save=False)
    else:
        field.save(getattr(photo, "name", f"{prefix}-{pk}.jpg"), photo, save=False)


def start_job(assignment: Assignment, reading, photo=None) -> Job:
    """Record job start meter reading and move booking SCHEDULED -> IN_PROGRESS."""
    meter = _to_decimal(reading, "hour-meter reading")
    if meter < 0:
        raise ValidationError("Hour-meter reading cannot be negative.")

    with transaction.atomic():
        locked_assignment = (
            Assignment.objects.select_for_update()
            .select_related("booking")
            .get(pk=assignment.pk)
        )
        booking = Booking.objects.select_for_update().get(pk=locked_assignment.booking_id)

        if not locked_assignment.is_active:
            raise ValidationError("This assignment is no longer active.")
        if booking.status != Booking.Status.SCHEDULED:
            raise ValidationError("Only scheduled bookings can be started.")
        if Job.objects.filter(assignment=locked_assignment).exists():
            raise ValidationError("This job has already been started.")

        job = Job(
            assignment=locked_assignment,
            started_at=timezone.now(),
            start_hour_meter=meter,
        )
        _attach_photo(job.start_photo, photo, "start", locked_assignment.pk)
        job.full_clean(exclude=["start_photo", "end_photo"])
        job.save()

        try:
            transition(booking, Booking.Status.IN_PROGRESS)
        except InvalidTransition as exc:
            raise ValidationError(str(exc)) from exc

    return job


def complete_job(job: Job, end_reading, acres, photo=None) -> Job:
    """Record job completion, move booking IN_PROGRESS -> COMPLETED, and issue a bill."""
    end_meter = _to_decimal(end_reading, "ending hour-meter reading")
    if end_meter < 0:
        raise ValidationError("Ending hour-meter reading cannot be negative.")

    acres_covered = _to_decimal(acres, "acres covered")
    if acres_covered <= 0:
        raise ValidationError("Acres covered must be greater than zero.")

    with transaction.atomic():
        locked_job = (
            Job.objects.select_for_update()
            .select_related("assignment__booking")
            .get(pk=job.pk)
        )
        booking = Booking.objects.select_for_update().get(pk=locked_job.assignment.booking_id)
        machine = Machine.objects.select_for_update().get(pk=locked_job.assignment.machine_id)

        if not locked_job.assignment.is_active:
            raise ValidationError("This assignment is no longer active.")
        if locked_job.started_at is None or locked_job.start_hour_meter is None:
            raise ValidationError("This job has not been started.")
        if locked_job.ended_at is not None:
            raise ValidationError("This job has already been completed.")
        if booking.status != Booking.Status.IN_PROGRESS:
            raise ValidationError("Only an in-progress booking can be completed.")
        if end_meter < locked_job.start_hour_meter:
            raise ValidationError("The ending meter reading must be at least the starting reading.")

        locked_job.ended_at = timezone.now()
        locked_job.end_hour_meter = end_meter
        locked_job.acres_covered = acres_covered
        _attach_photo(locked_job.end_photo, photo, "end", locked_job.pk)
        locked_job.full_clean(exclude=["start_photo", "end_photo"])
        locked_job.save()

        if end_meter > machine.engine_hours:
            machine.engine_hours = end_meter
            machine.save(update_fields=["engine_hours"])

        try:
            transition(booking, Booking.Status.COMPLETED)
        except InvalidTransition as exc:
            raise ValidationError(str(exc)) from exc

        create_bill_for_job(locked_job)

    return locked_job


def report_breakdown(
    machine: Machine, description: str, reported_by: Operator | None = None
) -> Breakdown:
    """Create a Breakdown record and mark the machine BROKEN in one transaction."""
    text = (description or "").strip()
    if not text:
        raise ValidationError("Enter a breakdown description.")

    with transaction.atomic():
        locked_machine = Machine.objects.select_for_update().get(pk=machine.pk)
        if locked_machine.status == Machine.Status.RETIRED:
            raise ValidationError("Cannot report a breakdown on a retired machine.")

        breakdown = Breakdown(
            machine=locked_machine,
            reported_by=reported_by,
            description=text,
        )
        breakdown.full_clean()
        breakdown.save()

        locked_machine.status = Machine.Status.BROKEN
        locked_machine.save(update_fields=["status"])
        machine.status = locked_machine.status

    return breakdown
