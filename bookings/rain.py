"""Sowing rain rule: rain-dependent machines wait until the village has 100 mm of rain this season."""

from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

import httpx
from django.db.models import Sum
from django.utils import timezone

from core.models import Village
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


FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
FETCH_TIMEOUT_SECONDS = 10
USER_AGENT = "KhetSaathi/1.0"
MAX_PAST_DAYS = 92
ONE_DECIMAL = Decimal("0.1")


def fetch_village(village, days, timeout=FETCH_TIMEOUT_SECONDS):
    """Return ``[(date, Decimal mm)]`` for the past ``days`` days and the forecast day. Only coordinates are sent."""
    response = httpx.get(
        FORECAST_URL,
        params={
            "latitude": str(village.lat),
            "longitude": str(village.lng),
            "daily": "precipitation_sum",
            "past_days": days,
            "forecast_days": 1,
            "timezone": "Asia/Kolkata",
        },
        headers={"User-Agent": USER_AGENT},
        timeout=timeout,
    )
    response.raise_for_status()
    daily = response.json()["daily"]
    readings = []
    for day_text, value in zip(daily["time"], daily["precipitation_sum"]):
        if value is None:
            continue
        mm = Decimal(str(value)).quantize(ONE_DECIMAL, rounding=ROUND_HALF_UP)
        readings.append((date.fromisoformat(day_text), mm))
    return readings


@dataclass
class RainFetch:
    """What a fetch run did. ``lines`` has one line per village and ``warnings`` one per village that failed."""

    villages_fetched: int = 0
    readings_saved: int = 0
    skipped_manual: int = 0
    failures: int = 0
    villages_without_coordinates: int = 0
    lines: list = field(default_factory=list)
    warnings: list = field(default_factory=list)


def fetch_rainfall(days=7, village_ids=None, dry_run=False, timeout=FETCH_TIMEOUT_SECONDS):
    """Fetch daily rain from Open-Meteo for villages with coordinates and store it as API readings.

    Manual readings are never overwritten. A village that fails is counted and skipped; the others carry on.
    """
    today = timezone.localdate()
    result = RainFetch()
    result.villages_without_coordinates = Village.objects.filter(lat__isnull=True).count() + Village.objects.filter(
        lat__isnull=False, lng__isnull=True,
    ).count()
    villages = Village.objects.filter(lat__isnull=False, lng__isnull=False).select_related("district").order_by("pk")
    if village_ids:
        villages = villages.filter(pk__in=village_ids)
    for village in villages:
        try:
            readings = fetch_village(village, days, timeout=timeout)
        except (httpx.HTTPError, ValueError, KeyError, TypeError, IndexError) as error:
            result.failures += 1
            result.warnings.append(f"Warning: could not fetch rain for {village} (id {village.pk}): {error.__class__.__name__}")
            continue
        result.villages_fetched += 1
        village_saved = village_manual = 0
        for day, mm in readings:
            if day > today:
                continue
            existing = RainfallReading.objects.filter(village=village, date=day).first()
            if existing and existing.source == RainfallReading.Source.MANUAL:
                village_manual += 1
                continue
            village_saved += 1
            if not dry_run:
                record_reading(village, day, mm, source=RainfallReading.Source.API)
        result.readings_saved += village_saved
        result.skipped_manual += village_manual
        result.lines.append(f"{village} (id {village.pk}): {village_saved} to save, {village_manual} manual kept")
    return result
