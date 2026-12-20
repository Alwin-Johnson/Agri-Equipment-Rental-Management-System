"""Service functions for field job execution and machine breakdowns."""

import logging
from datetime import datetime, time, timedelta
from functools import partial
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django.core.exceptions import ValidationError
from django.conf import settings
from django.core.files.base import ContentFile
from django.db import transaction
from django.db.backends.postgresql.psycopg_any import DateTimeTZRange
from django.db.models import Q
from django.utils import timezone

from billing.services import create_bill_for_job
from bookings.follow_up import offer_for_job
from bookings.models import Assignment, Booking
from bookings.status import InvalidTransition, transition
from core.models import Machine, MachineType, Operator
from notifications.models import NotificationLog
from notifications.farmer_updates import work_started
from notifications.messages import job_completed, job_confirmation_markup
from notifications.service import notify, notify_staff
from .mechanic_alerts import active_mechanics_with_chat, alert_mechanics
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


def start_job(assignment: Assignment, reading, photo=None) -> Job:
    """Record job start meter reading and move booking SCHEDULED -> IN_PROGRESS."""
    meter = _to_decimal(reading, "hour-meter reading")
    if meter < 0:
        raise ValidationError("Hour-meter reading cannot be negative.")

    with transaction.atomic():
        machine = Machine.objects.select_for_update().get(pk=assignment.machine_id)
        locked_assignment = (
            Assignment.objects.select_for_update()
            .select_related("booking")
            .get(pk=assignment.pk)
        )
        booking = Booking.objects.select_for_update().get(pk=locked_assignment.booking_id)

        if not locked_assignment.is_active:
            raise ValidationError("This assignment is no longer active.")
        if machine.status == Machine.Status.BROKEN:
            raise ValidationError("This machine has an unresolved breakdown.")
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

        transaction.on_commit(partial(
            notify, farmer=booking.farmer, template_key=f"work_started:{job.pk}", text=work_started(job),
        ))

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


def complete_job(job: Job, end_reading, acres, photo=None, *, field_photo=None) -> Job:
    """Record job completion, move booking IN_PROGRESS -> COMPLETED, and issue a bill."""
    end_meter = _to_decimal(end_reading, "ending hour-meter reading")
    if end_meter < 0:
        raise ValidationError("Ending hour-meter reading cannot be negative.")

    acres_covered = _to_decimal(acres, "acres covered")
    if acres_covered <= 0:
        raise ValidationError("Acres covered must be greater than zero.")

    with transaction.atomic():
        machine = Machine.objects.select_for_update().get(pk=job.assignment.machine_id)
        locked_job = (
            Job.objects.select_for_update()
            .select_related("assignment__booking")
            .get(pk=job.pk)
        )
        booking = Booking.objects.select_for_update().get(pk=locked_job.assignment.booking_id)

        if not locked_job.assignment.is_active:
            raise ValidationError("This assignment is no longer active.")
        if locked_job.started_at is None or locked_job.start_hour_meter is None:
            raise ValidationError("This job has not been started.")
        if locked_job.ended_at is not None:
            raise ValidationError("This job has already been completed.")
        if booking.status != Booking.Status.IN_PROGRESS:
            raise ValidationError("Only an in-progress booking can be completed.")
        if machine.status == Machine.Status.BROKEN:
            raise ValidationError("This machine has an unresolved breakdown. Staff must resolve it before completion.")
        if end_meter < locked_job.start_hour_meter:
            raise ValidationError("The ending meter reading must be at least the starting reading.")

        locked_job.ended_at = timezone.now()
        locked_job.end_hour_meter = end_meter
        locked_job.acres_covered = acres_covered
        _attach_photo(locked_job.end_photo, photo, "end", locked_job.pk)
        if field_photo and not locked_job.field_photo:
            _attach_photo(locked_job.field_photo, field_photo, "field", locked_job.pk)
        locked_job.full_clean(exclude=["start_photo", "end_photo", "field_photo"])
        locked_job.save(
            update_fields=[
                "ended_at", "end_hour_meter", "acres_covered", "end_photo", "field_photo",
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


def notify_completed_job(job, bill):
    """Send the existing bill and confirmation prompt to the farmer."""
    farmer = job.assignment.booking.farmer
    follow_up = None
    # The extra button is a Telegram callback; WhatsApp messages carry no buttons, so no offer is shown there.
    if settings.NOTIFY_CHANNEL == "telegram":
        offer = offer_for_job(job)
        if offer is not None:
            follow_up = (offer.machine_type.name, offer.acres, offer.is_stubble)
    return notify(
        farmer=farmer,
        template_key=f"job_completed:{job.pk}",
        text=job_completed(job, bill, settings.UPI_VPA),
        reply_markup=job_confirmation_markup(job.pk, farmer.preferred_language, follow_up),
    )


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

        from bookings.rain import rain_status
        from bookings.scheduler import propose

        now = timezone.now()
        affected_type_ids = [
            locked_machine.machine_type_id,
            *MachineType.objects.filter(requires_machine_type_id=locked_machine.machine_type_id).values_list("pk", flat=True),
        ]
        waiting_candidates = list(
            Booking.objects.filter(
                status__in=(Booking.Status.REQUESTED, Booking.Status.QUEUED),
                machine_type_id__in=affected_type_ids,
                preferred_to__gte=timezone.localdate(now),
            )
            .exclude(assignments__is_active=True)
            .select_related("farmer", "machine_type", "village")
            .order_by("created_at", "pk")
        )
        earliest_before = {
            booking.pk: propose(booking, now=now)
            for booking in waiting_candidates
            if not booking.requires_rain or not rain_status(booking)["waiting"]
        }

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

        affected = list(
            Assignment.objects.filter(
                Q(machine=locked_machine) | Q(companion_machine=locked_machine),
                is_active=True,
                booking__status=Booking.Status.SCHEDULED,
                slot__overlap=DateTimeTZRange(timezone.now(), None),
            ).select_related("booking__farmer").order_by("pk")
        )
        active_jobs = list(
            Job.objects.select_for_update().filter(
                Q(assignment__machine=locked_machine) | Q(assignment__companion_machine=locked_machine),
                assignment__is_active=True,
                assignment__booking__status=Booking.Status.IN_PROGRESS,
                started_at__isnull=False, ended_at__isnull=True,
            ).select_related("assignment__booking")
        )
        waiting_bookings = []
        for booking in waiting_candidates:
            before = earliest_before.get(booking.pk)
            if before is None:
                continue
            after = propose(booking, now=now)
            if after is None or after.start > before.start:
                waiting_bookings.append((booking, after))

        def queue_farmer_notice(farmer, key, message):
            transaction.on_commit(
                lambda farmer=farmer, key=key, message=message: (
                    notify(farmer=farmer, template_key=key, text=message)
                    if not NotificationLog.objects.filter(template_key=key).exists() else None
                )
            )

        for job in active_jobs:
            note = f"Breakdown #{breakdown.pk}: work interrupted; staff review required."
            job.notes = f"{job.notes.rstrip()}\n{note}".strip()
            job.save(update_fields=["notes"])
            farmer = job.assignment.booking.farmer
            key = f"breakdown_job:{breakdown.pk}:{job.pk}"
            message = (
                f"बुकिंग #{job.assignment.booking_id}: {locked_machine.name} खराब हो गई है। "
                "चल रहा काम रुका है। दफ्तर आगे की व्यवस्था बताएगा।"
                if farmer.preferred_language == "hi" else
                f"Booking #{job.assignment.booking_id}: work stopped because {locked_machine.name} broke down. "
                "The office will confirm the next arrangement."
            )
            queue_farmer_notice(farmer, key, message)

        for assignment in affected:
            farmer = assignment.booking.farmer
            booking_id = assignment.booking_id
            if farmer.preferred_language == "hi":
                message = f"बुकिंग #{booking_id}: {locked_machine.name} में खराबी दर्ज हुई है। आपकी बुकिंग अभी निर्धारित है; कार्यालय नई व्यवस्था की पुष्टि करेगा।"
            else:
                message = f"Booking #{booking_id}: {locked_machine.name} has a reported breakdown. Your scheduled job may be delayed; the office will confirm any new arrangement."
            queue_farmer_notice(farmer, f"breakdown_booking:{breakdown.pk}:{assignment.pk}", message)

        for booking, after in waiting_bookings:
            farmer = booking.farmer
            if after is None:
                english = "No free slot remains within your requested dates."
                hindi = "आपकी चुनी तारीखों में अभी कोई खाली समय नहीं है।"
            else:
                proposed_time = timezone.localtime(after.start).strftime("%d/%m/%Y %H:%M")
                english = f"The earliest available slot is now {proposed_time}."
                hindi = f"सबसे जल्दी उपलब्ध समय अब {proposed_time} है।"
            if farmer.preferred_language == "hi":
                message = (
                    f"बुकिंग #{booking.pk}: {locked_machine.name} खराब होने से आपकी {booking.machine_type.name} बुकिंग में देरी हो सकती है। "
                    f"{hindi} आपकी कतार की जगह वही है; कार्यालय अंतिम समय बताएगा।"
                )
            else:
                message = (
                    f"Booking #{booking.pk}: {locked_machine.name} broke down. {english} "
                    "Your place in the queue is unchanged; the office will confirm your schedule."
                )
            queue_farmer_notice(farmer, f"breakdown_waiting:{breakdown.pk}:{booking.pk}", message)

        staff_text = (
            f"Machine {locked_machine.name} breakdown: {text}. "
            f"Operator: {reported_by.name if reported_by else 'unknown'}. "
            f"Active jobs: {', '.join(str(job.pk) for job in active_jobs) or 'none'}. "
            f"Affected bookings: {', '.join(str(row.booking_id) for row in affected) or 'none'}. "
            f"Waiting bookings: {', '.join(str(booking.pk) for booking, _ in waiting_bookings) or 'none'}."
        )
        transaction.on_commit(
            lambda: notify_staff(template_key=f"breakdown_reported:{breakdown.pk}", text=staff_text)
        )

        try:
            with transaction.atomic():
                if active_mechanics_with_chat().exists():
                    # Sent after commit; alert_mechanics never raises, so a Telegram failure cannot undo this report.
                    transaction.on_commit(lambda breakdown_id=breakdown.pk: alert_mechanics(breakdown_id))
                else:
                    NotificationLog.objects.create(
                        farmer=None,
                        operator=reported_by,
                        channel=NotificationLog.Channel.TELEGRAM,
                        template_key=f"breakdown_reported:{breakdown.pk}",
                        text=(
                            f"Machine {locked_machine.name} breakdown: {text}. "
                            f"Operator: {reported_by.name if reported_by else 'unknown'}. "
                            f"Active jobs: {', '.join(str(job.pk) for job in active_jobs) or 'none'}. "
                            f"Affected bookings: {', '.join(str(row.booking_id) for row in affected) or 'none'}."
                        ),
                        status=NotificationLog.Status.NO_CHANNEL,
                        error="No mechanic linked; link one in Settings → Mechanics so the alert reaches the workshop",
                    )
        except Exception:
            logger.warning(
                "Could not record mechanic alert for breakdown %s", breakdown.pk, exc_info=True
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


class FarmerAlreadyAnswered(Exception):
    """The farmer already answered this job. ``decision`` is the answer on record."""

    def __init__(self, decision: str):
        super().__init__(decision)
        self.decision = decision


def record_farmer_confirmation(job: Job, decision: str, *, via: str, signature=None, reason: str = "") -> Job:
    """Store the farmer's one answer for a completed job (``Job.FarmerConfirmation.CONFIRMED`` or ``DISPUTED``).

    Used by the Telegram buttons and the operator's phone. A dispute sets the same field the Telegram
    dispute always set, which is what billing reads (``billing.queries.in_dispute``). A reason, when given,
    is kept in the job notes because the dispute itself has no other text field.
    """
    confirmed = Job.FarmerConfirmation.CONFIRMED
    disputed = Job.FarmerConfirmation.DISPUTED
    if decision not in (confirmed, disputed):
        raise ValidationError("Unknown farmer decision.")
    with transaction.atomic():
        locked = Job.objects.select_for_update().get(pk=job.pk)
        if locked.ended_at is None:
            raise ValidationError("The farmer can only confirm a completed job.")
        if locked.farmer_confirmation != Job.FarmerConfirmation.PENDING:
            raise FarmerAlreadyAnswered(locked.farmer_confirmation)
        locked.farmer_confirmation = decision
        locked.confirmed_at = timezone.now()
        locked.confirmed_via = via
        update_fields = ["farmer_confirmation", "confirmed_at", "confirmed_via"]
        if decision == disputed and reason.strip():
            stamp = timezone.localtime(locked.confirmed_at).strftime("%d %b %Y %H:%M")
            locked.notes = "\n".join(filter(None, [locked.notes, f"Farmer disputed on {stamp}: {reason.strip()}"]))
            update_fields.append("notes")
        if decision == confirmed and signature:
            _attach_photo(locked.farmer_signature, signature, "signature", locked.pk)
            update_fields.append("farmer_signature")
        locked.save(update_fields=update_fields)
    return locked
