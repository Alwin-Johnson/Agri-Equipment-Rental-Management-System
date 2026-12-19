"""Service functions for farmer-facing booking flows."""

from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Case, IntegerField, Prefetch, Value, When
from django.utils import timezone

from core.models import Machine, TelegramBookingLimits
from core.formatting import format_decimal
from .models import Assignment, Booking
from .status import InvalidTransition, transition

STATUS_LABELS_HI = {
    Booking.Status.REQUESTED: "अनुरोध मिला",
    Booking.Status.QUEUED: "कतार में",
    Booking.Status.SCHEDULED: "तय",
    Booking.Status.IN_PROGRESS: "काम चल रहा है",
    Booking.Status.COMPLETED: "पूरा",
    Booking.Status.CANCELLED: "रद्द",
}


def booking_today():
    return timezone.localdate(timezone.now(), timezone.get_default_timezone())


def _active_assignment(booking: Booking):
    if hasattr(booking, "prefetched_active_assignments"):
        items = booking.prefetched_active_assignments
        return items[0] if items else None
    return booking.active_assignment


def create_booking_from_bot(
    *,
    farmer,
    machine_type,
    village,
    area_value,
    area_unit,
    preferred_from,
    preferred_to,
    raw_message="",
    crop="",
    notes="",
    source=Booking.Source.TELEGRAM_BUTTONS,
    follow_up_of=None,
) -> Booking:
    """Validate and create a farmer booking originating from Telegram."""
    errors = {}
    today = booking_today()
    limits = TelegramBookingLimits.current()

    if source not in Booking.Source.values:
        source = Booking.Source.TELEGRAM_BUTTONS

    if not isinstance(crop, str):
        errors["crop"] = "Enter a valid crop name."
        crop = ""
    crop = crop.strip()
    if len(crop) > 100:
        errors["crop"] = "Crop name must be at most 100 characters."

    try:
        area = area_value if isinstance(area_value, Decimal) else Decimal(str(area_value))
    except (InvalidOperation, TypeError, ValueError):
        area = None
        errors["area_value"] = "Enter a valid area greater than zero."

    if area is not None:
        if not area.is_finite() or area <= 0:
            errors["area_value"] = "The area must be greater than zero."
        elif area_unit in Booking.AreaUnit.values:
            acres_rounded = Booking.calculate_acres(area, area_unit, village)
            if acres_rounded > limits.max_area_acres:
                errors["area_value"] = f"The area cannot be more than {format_decimal(limits.max_area_acres)} acres."

    if area_unit not in Booking.AreaUnit.values:
        errors["area_unit"] = "Choose a valid area unit."

    if preferred_from is None:
        errors["preferred_from"] = "Choose a valid start date."
    else:
        if preferred_from < today:
            errors["preferred_from"] = "The start date must be today or later."
        elif preferred_from > today + timedelta(days=limits.max_advance_days):
            errors["preferred_from"] = f"Bookings can be made at most {limits.max_advance_days} days ahead."

    if preferred_to is None:
        errors["preferred_to"] = "Choose a valid end date."
    elif preferred_from is not None:
        if preferred_to < preferred_from:
            errors["preferred_to"] = "The end date must be on or after the start date."
        elif (preferred_to - preferred_from).days > limits.max_range_days:
            errors["preferred_to"] = f"The date window can be at most {limits.max_range_days} days."

    if not Machine.objects.filter(machine_type=machine_type).exclude(status=Machine.Status.RETIRED).exists():
        errors["machine_type"] = "No active machines are available for this equipment type."

    if errors:
        raise ValidationError(errors)

    booking = Booking(
        farmer=farmer,
        machine_type=machine_type,
        village=village,
        area_value=area,
        area_unit=area_unit,
        preferred_from=preferred_from,
        preferred_to=preferred_to,
        status=Booking.Status.REQUESTED,
        source=source,
        raw_message=raw_message,
        crop=crop,
        notes=notes,
        follow_up_of=follow_up_of,
    )
    booking.full_clean()
    booking.save()
    return booking


def farmer_bookings(farmer, limit: int = 5) -> list[Booking]:
    """Return recent non-cancelled bookings first, then the latest cancelled ones."""
    active_assignments = Prefetch(
        "assignments",
        queryset=Assignment.objects.filter(is_active=True).select_related("machine", "operator"),
        to_attr="prefetched_active_assignments",
    )
    return list(
        Booking.objects.filter(farmer=farmer)
        .select_related("machine_type", "village", "village__district")
        .prefetch_related(active_assignments)
        .annotate(
            is_cancelled=Case(
                When(status=Booking.Status.CANCELLED, then=Value(1)),
                default=Value(0),
                output_field=IntegerField(),
            )
        )
        .order_by("is_cancelled", "-created_at", "-pk")[:limit]
    )


def booking_summary_text(booking: Booking, language: str | None) -> str:
    """Format a single-line Hindi or English summary for a booking."""
    hindi = bool(language) and language.lower().startswith("hi")
    area_text = format_decimal(booking.area_acres)
    if booking.preferred_from == booking.preferred_to:
        date_text = f"{booking.preferred_from:%d/%m}"
    else:
        date_text = f"{booking.preferred_from:%d/%m}–{booking.preferred_to:%d/%m}"

    if hindi:
        status_label = STATUS_LABELS_HI.get(booking.status, booking.get_status_display())
        line = (
            f"#{booking.pk} · {booking.machine_type.name} · {booking.village.name}"
            f" · {area_text} एकड़ · {date_text} · {status_label}"
        )
    else:
        status_label = booking.get_status_display()
        line = (
            f"#{booking.pk} · {booking.machine_type.name} · {booking.village.name}"
            f" · {area_text} acres · {date_text} · {status_label}"
        )

    if booking.crop:
        line += f" · {'फसल' if hindi else 'Crop'}: {booking.crop}"

    assignment = _active_assignment(booking)
    if assignment is not None:
        tz = timezone.get_default_timezone()
        slot = assignment.slot
        if slot and slot.lower and slot.upper:
            start = timezone.localtime(slot.lower, tz)
            end = timezone.localtime(slot.upper, tz)
            if start.date() == end.date():
                slot_text = f"{start:%d/%m %H:%M}–{end:%H:%M}"
            else:
                slot_text = f"{start:%d/%m %H:%M}–{end:%d/%m %H:%M}"
            line += f" ({slot_text}, {assignment.machine.name}, {assignment.operator.name})"
        else:
            line += f" ({assignment.machine.name}, {assignment.operator.name})"

    return line


def farmer_cancel_booking(farmer, booking: Booking) -> Booking:
    """Allow a farmer to cancel their own REQUESTED or QUEUED booking."""
    with transaction.atomic():
        locked = Booking.objects.select_for_update().get(pk=booking.pk)
        if locked.farmer_id != farmer.pk:
            raise ValidationError("You can only cancel your own booking.")
        if locked.status not in (Booking.Status.REQUESTED, Booking.Status.QUEUED):
            raise InvalidTransition("Only requested or queued bookings can be cancelled here.")
        transition(locked, Booking.Status.CANCELLED)
        booking.status = locked.status
        booking.updated_at = locked.updated_at
    return booking
