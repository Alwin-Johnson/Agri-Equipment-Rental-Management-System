"""Fetch daily rainfall for villages with coordinates from Open-Meteo and store it as API readings."""

from datetime import date
from decimal import ROUND_HALF_UP, Decimal

import httpx
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from core.models import Village
from bookings.models import RainfallReading
from bookings.rain import record_reading

FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
TIMEOUT_SECONDS = 10
USER_AGENT = "KhetSaathi/1.0"
MAX_PAST_DAYS = 92
ONE_DECIMAL = Decimal("0.1")


class Command(BaseCommand):
    help = (
        "Fetch daily rainfall for villages with coordinates from Open-Meteo. Only coordinates are sent. "
        "Manual readings are never overwritten."
    )

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=7, help="How many past days to fetch (default 7).")
        parser.add_argument("--village", type=int, action="append", dest="villages", metavar="ID",
                            help="Only fetch this village id. Repeat for more villages.")
        parser.add_argument("--dry-run", action="store_true", help="Print what would be saved without writing.")

    def handle(self, *args, **options):
        days = options["days"]
        if not 1 <= days <= MAX_PAST_DAYS:
            raise CommandError(f"--days must be between 1 and {MAX_PAST_DAYS}.")
        today = timezone.localdate()
        villages = Village.objects.filter(lat__isnull=False, lng__isnull=False).select_related("district").order_by("pk")
        if options["villages"]:
            villages = villages.filter(pk__in=options["villages"])
        dry_run = options["dry_run"]

        fetched = saved = skipped_manual = failures = 0
        for village in villages:
            try:
                readings = fetch_village(village, days)
            except (httpx.HTTPError, ValueError, KeyError, TypeError, IndexError) as error:
                failures += 1
                self.stderr.write(f"Warning: could not fetch rain for {village} (id {village.pk}): {error.__class__.__name__}")
                continue
            fetched += 1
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
            saved += village_saved
            skipped_manual += village_manual
            self.stdout.write(f"{village} (id {village.pk}): {village_saved} to save, {village_manual} manual kept")

        verb = "would save" if dry_run else "saved"
        self.stdout.write(
            f"Villages fetched: {fetched}. Readings {verb}: {saved}. "
            f"Readings skipped because they were manual: {skipped_manual}. Failures: {failures}."
        )
        if dry_run:
            self.stdout.write("Dry run: nothing was written.")


def fetch_village(village, days):
    """Return ``[(date, Decimal mm)]`` for the past ``days`` days and the forecast day."""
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
        timeout=TIMEOUT_SECONDS,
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
