"""Record a missed call as the provider webhook would, for demos without a provider or tunnel."""

from django.core.management.base import BaseCommand, CommandError

from bookings.missed_calls import record_missed_call


class Command(BaseCommand):
    help = "Record a missed call from a phone number, the same way the /calls/missed/ webhook does."

    def add_arguments(self, parser):
        parser.add_argument("phone", help="Caller's 10-digit Indian mobile number (+91 and spaces are fine).")

    def handle(self, *args, **options):
        try:
            call = record_missed_call(options["phone"], provider="simulate")
        except ValueError as error:
            raise CommandError(str(error)) from error
        farmer = f" (farmer: {call.farmer})" if call.farmer_id else " (new caller)"
        self.stdout.write(f"Missed call #{call.pk} from {call.phone}{farmer}: {call.count} call{'s' if call.count != 1 else ''} · {call.get_status_display()}")
