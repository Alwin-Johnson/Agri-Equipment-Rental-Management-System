"""Sowing rain rule: rain-dependent machines wait until the village has 100 mm of rain this season."""

from datetime import date
from decimal import Decimal

from django.db.models import Sum
from django.utils import timezone

from .models import Booking, RainfallReading
from .scheduling import day_label

RAIN_THRESHOLD_MM = Decimal("100")
OVERRIDE_LABEL = "Field is ready (farmer confirmed)"
ZERO_MM = Decimal("0")
OPEN_STATUSES = (Booking.Status.REQUESTED, Booking.Status.QUEUED)


def season_start(day):
    """The most recent 1 June on or before ``day``."""
    june_first = date(day.year, 6, 1)
    return june_first if day >= june_first else date(day.year - 1, 6, 1)


def season_rain(village, upto=None):
    """Total rain recorded for ``village`` from the season start up to and including ``upto`` (today, IST, by default)."""
    today = upto or timezone.localdate()
    total = RainfallReading.objects.filter(
        village=village, date__gte=season_start(today), date__lte=today,
    ).aggregate(total=Sum("mm"))["total"]
    return total or ZERO_MM


def rain_totals(village_ids, upto=None):
    """Season totals for many villages in one query: ``{village_id: Decimal}``. Villages with no readings get 0."""
    today = upto or timezone.localdate()
    totals = {village_id: ZERO_MM for village_id in village_ids}
    if not totals:
        return totals
    rows = RainfallReading.objects.filter(
        village_id__in=list(totals), date__gte=season_start(today), date__lte=today,
    ).values("village_id").annotate(total=Sum("mm"))
    for row in rows:
        totals[row["village_id"]] = row["total"]
    return totals


def rain_status(booking, mm=None, upto=None):
    """Rain position for a booking. ``mm`` is the season total if the caller already has it."""
    today = upto or timezone.localdate()
    start = season_start(today)
    required = bool(booking.requires_rain)
    if required and mm is None:
        mm = season_rain(booking.village, today)
    if not required:
        return {
            "required": False, "mm": mm, "threshold": RAIN_THRESHOLD_MM, "ready": True,
            "season_start": start, "short_by": ZERO_MM, "waiting": False,
        }
    mm = Decimal(mm)
    ready = mm >= RAIN_THRESHOLD_MM
    return {
        "required": True, "mm": mm, "threshold": RAIN_THRESHOLD_MM, "ready": ready,
        "season_start": start, "short_by": ZERO_MM if ready else RAIN_THRESHOLD_MM - mm,
        "waiting": not ready,
    }


def record_reading(village, day, mm, source=RainfallReading.Source.MANUAL):
    """Create or replace the reading for ``village`` on ``day``."""
    reading, _ = RainfallReading.objects.update_or_create(
        village=village, date=day, defaults={"mm": mm, "source": source},
    )
    return reading


def format_mm(value):
    """Plain millimetres without trailing zeros: 64.0 -> '64', 12.5 -> '12.5'."""
    return format(Decimal(value).normalize(), "f")


def rain_waiting(bookings, upto=None):
    """``[(booking, status)]`` for the bookings that need rain and are still short. One rain query for all of them."""
    needing = [booking for booking in bookings if booking.requires_rain]
    totals = rain_totals({booking.village_id for booking in needing}, upto=upto)
    waiting = []
    for booking in needing:
        status = rain_status(booking, mm=totals[booking.village_id], upto=upto)
        if status["waiting"]:
            waiting.append((booking, status))
    return waiting


def group_waiting_message(waiting):
    """Refusal for a group run that includes fields still waiting for rain. Names every one of them."""
    names = "; ".join(
        f"{booking.farmer} ({booking.village.name}, {format_mm(status['mm'])} mm)" for booking, status in waiting
    )
    return (
        f"{RAIN_THRESHOLD_MM:g} mm of rain is needed before these fields can be sown: {names}. "
        f"Tick '{OVERRIDE_LABEL}' if the farmers confirm the soil is wet enough. Nothing was scheduled."
    )


def apply_override(booking, username, status):
    """Record on the booking that the rain rule was overridden. Saves only the notes; the caller saves the status."""
    line = override_note(username, status)
    booking.notes = f"{booking.notes}\n{line}" if booking.notes else line
    booking.save(update_fields=["notes", "updated_at"])


def waiting_message(booking, status):
    """Plain-English refusal for assigning a booking whose field is still too dry."""
    return (
        f"{booking.village.name} has had {format_mm(status['mm'])} mm of rain since {day_label(status['season_start'])}; "
        f"{booking.machine_type.name} bookings wait for {format_mm(RAIN_THRESHOLD_MM)} mm. "
        f"Tick '{OVERRIDE_LABEL}' if the farmer confirms the soil is wet enough."
    )


def override_note(username, status, day=None):
    day = day or timezone.localdate()
    return f"Rain rule overridden by {username} on {day_label(day)} at {format_mm(status['mm'])} mm."


def rain_line(status):
    """The booking detail line, e.g. 'Rain: 64 of 100 mm since 1 Jun, waiting'."""
    state = "waiting" if status["waiting"] else "ready"
    return (
        f"Rain: {format_mm(status['mm'])} of {format_mm(status['threshold'])} mm "
        f"since {day_label(status['season_start'])}, {state}"
    )
