"""Service functions for field job execution and machine breakdowns."""

import logging
from datetime import datetime, time, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.db import transaction
from django.db.backends.postgresql.psycopg_any import DateTimeTZRange
from django.utils import timezone

from billing.services import create_bill_for_job
from bookings.models import Assignment, Booking
from bookings.status import InvalidTransition, transition
from core.models import Machine, MachineType, Operator
from notifications.models import NotificationLog
from .models import Breakdown, DieselFill, Job

logger = logging.getLogger(__name__)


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


def _validated_stoppage(stoppage_minutes) -> int:
    if stoppage_minutes is None:
        return 0
    if isinstance(stoppage_minutes, bool) or not isinstance(stoppage_minutes, int) or not 0 <= stoppage_minutes <= 1440:
        raise ValidationError("Stoppage must be whole minutes between 0 and 1440.")
    return stoppage_minutes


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


def set_job_location(job: Job, lat, lng) -> Job:
    """Record the field location while a job is active."""
    latitude = _to_decimal(lat, "latitude")
    longitude = _to_decimal(lng, "longitude")
    if latitude < -90 or latitude > 90:
        raise ValidationError("Latitude must be between -90 and 90.")
    if longitude < -180 or longitude > 180:
        raise ValidationError("Longitude must be between -180 and 180.")

    with transaction.atomic():
        locked_job = Job.objects.select_for_update().select_related("assignment__booking").get(pk=job.pk)
        if (
            not locked_job.assignment.is_active or locked_job.started_at is None
            or locked_job.ended_at is not None or locked_job.assignment.booking.status != Booking.Status.IN_PROGRESS
        ):
            raise ValidationError("Location can only be recorded while the job is active.")
        locked_job.lat = latitude.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
        locked_job.lng = longitude.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
        locked_job.save(update_fields=["lat", "lng"])

    return locked_job


def complete_job(
    job: Job, end_reading, acres, photo=None, *, field_photo=None, stoppage_minutes=None
) -> Job:
    """Record job completion, move booking IN_PROGRESS -> COMPLETED, and issue a bill."""
    end_meter = _to_decimal(end_reading, "ending hour-meter reading")
    if end_meter < 0:
        raise ValidationError("Ending hour-meter reading cannot be negative.")

    acres_covered = _to_decimal(acres, "acres covered")
    if acres_covered <= 0:
        raise ValidationError("Acres covered must be greater than zero.")

    stoppage = _validated_stoppage(stoppage_minutes)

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
        if booking.machine_type.billing_unit == MachineType.BillingUnit.HOUR and Decimal(stoppage) > (end_meter - locked_job.start_hour_meter) * 60:
            raise ValidationError("Non-billable stoppage cannot exceed the recorded meter hours.")

        locked_job.ended_at = timezone.now()
        locked_job.end_hour_meter = end_meter
        locked_job.acres_covered = acres_covered
        _attach_photo(locked_job.end_photo, photo, "end", locked_job.pk)
        if field_photo and not locked_job.field_photo:
            _attach_photo(locked_job.field_photo, field_photo, "field", locked_job.pk)
        locked_job.stoppage_minutes = stoppage
        locked_job.full_clean(exclude=["start_photo", "end_photo", "field_photo"])
        locked_job.save(
            update_fields=[
                "ended_at", "end_hour_meter", "acres_covered", "stoppage_minutes", "end_photo", "field_photo",
            ]
        )

        # ponytail: free the rest of the planned slot so the machine and operator can be booked again
        # right away. "[]" keeps the range non-empty when the job ended before the planned start.
        assignment = locked_job.assignment
        if assignment.slot.upper is None or locked_job.ended_at < assignment.slot.upper:
            end = max(locked_job.ended_at, assignment.slot.lower)
            assignment.slot = DateTimeTZRange(assignment.slot.lower, end, "[]")
            assignment.save(update_fields=["slot"])

        if end_meter > machine.engine_hours:
            machine.engine_hours = end_meter
            machine.save(update_fields=["engine_hours"])

        try:
            transition(booking, Booking.Status.COMPLETED)
        except InvalidTransition as exc:
            raise ValidationError(str(exc)) from exc

        create_bill_for_job(locked_job)

    return locked_job


def record_diesel_fill(
    *, machine: Machine, litres, cost, filled_at, job=None, operator=None
) -> DieselFill:
    """Validate and record a diesel fill; the bot must call this rather than write DieselFill."""
    litres_value = _to_decimal(litres, "litres")
    if litres_value <= 0:
        raise ValidationError("Litres must be greater than zero.")
    cost_value = _to_decimal(cost, "cost")
    if cost_value < 0:
        raise ValidationError("Cost cannot be negative.")
    if not isinstance(filled_at, datetime) or timezone.is_naive(filled_at):
        raise ValidationError("Filled at must be a timezone-aware datetime.")
    if filled_at > timezone.now() + timedelta(minutes=5):
        raise ValidationError("Filled at cannot be in the future.")

    with transaction.atomic():
        if job is not None:
            locked_job = Job.objects.select_for_update().select_related("assignment").get(pk=job.pk)
            if locked_job.assignment.machine_id != machine.pk:
                raise ValidationError("The job must belong to this machine.")
            if operator is not None and (locked_job.assignment.operator_id != operator.pk or not locked_job.assignment.is_active or locked_job.started_at is None):
                raise ValidationError("This job no longer belongs to your active assignments.")
            job = locked_job

        if operator is not None:
            tz = timezone.get_default_timezone()
            start = datetime.combine(timezone.localdate(), time.min, tzinfo=tz)
            allowed = Assignment.objects.select_for_update().filter(
                operator_id=operator.pk, operator__is_active=True, machine_id=machine.pk,
                is_active=True, slot__overlap=DateTimeTZRange(start, start + timedelta(days=1)),
            ).first()
            if allowed is None:
                raise ValidationError("This machine is no longer assigned to you today.")
        locked_machine = Machine.objects.select_for_update().get(pk=machine.pk)
        if locked_machine.status == Machine.Status.RETIRED:
            raise ValidationError("Cannot record a diesel fill on a retired machine.")

        fill = DieselFill(
            machine=locked_machine,
            job=job,
            litres=litres_value,
            cost=cost_value,
            filled_at=filled_at,
        )
        fill.full_clean()
        fill.save()

    return fill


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
        if Breakdown.objects.filter(machine=locked_machine, resolved_at__isnull=True).exists():
            raise ValidationError("This machine already has an open breakdown.")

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

        try:
            # Best effort only: a missing mechanic identity must not undo the breakdown.
            with transaction.atomic():
                NotificationLog.objects.create(
                    farmer=None,
                    operator=reported_by,
                    channel=NotificationLog.Channel.TELEGRAM,
                    template_key=f"breakdown_reported:{breakdown.pk}",
                    text=(
                        f"Machine {locked_machine.name} breakdown: {text}. "
                        f"Operator: {reported_by.name if reported_by else 'unknown'}."
                    ),
                    status=NotificationLog.Status.NO_CHANNEL,
                    error="No mechanic Telegram identity configured; office staff must follow up",
                )
        except Exception:
            logger.warning(
                "Could not record follow-up log for breakdown %s", breakdown.pk, exc_info=True
            )

    return breakdown


def future_assignments_for_machine(machine: Machine) -> list[dict]:
    """List upcoming scheduled assignments of a machine for staff re-planning."""
    now = timezone.now()
    assignments = (
        Assignment.objects.filter(
            machine=machine,
            is_active=True,
            booking__status=Booking.Status.SCHEDULED,
            slot__overlap=DateTimeTZRange(now, None),
        )
        .select_related("booking__farmer")
        .order_by("slot", "pk")
    )
    return [
        {
            "booking_id": assignment.booking_id,
            "farmer_name": assignment.booking.farmer.name,
            "farmer_phone": assignment.booking.farmer.phone,
            "start": timezone.localtime(assignment.slot.lower),
            "end": timezone.localtime(assignment.slot.upper),
        }
        for assignment in assignments
    ]
