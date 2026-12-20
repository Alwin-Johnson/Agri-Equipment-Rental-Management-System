"""Fetch daily rainfall for villages with coordinates from Open-Meteo and store it as API readings."""

from django.core.management.base import BaseCommand, CommandError

from bookings.rain import MAX_PAST_DAYS, fetch_rainfall, fetch_village, schedule_change_summary  # noqa: F401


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
        dry_run = options["dry_run"]
        result = fetch_rainfall(days=days, village_ids=options["villages"], dry_run=dry_run)
        for warning in result.warnings:
            self.stderr.write(warning)
        for line in result.lines:
            self.stdout.write(line)
        verb = "would save" if dry_run else "saved"
        self.stdout.write(
            f"Villages fetched: {result.villages_fetched}. Readings {verb}: {result.readings_saved}. "
            f"Readings skipped because they were manual: {result.skipped_manual}. Failures: {result.failures}."
        )
        if dry_run:
            self.stdout.write("Dry run: nothing was written.")
        else:
            self.stdout.write(f"Scheduling changes: {schedule_change_summary(result)}.")
