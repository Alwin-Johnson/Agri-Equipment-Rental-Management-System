from django.core.management.base import BaseCommand

from notifications.reminders import run_due_reminders


class Command(BaseCommand):
    help = "Send balance reminders and tomorrow's job reminders."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="List due reminders without sending or logging.")

    def handle(self, *args, **options):
        return run_due_reminders(dry_run=options["dry_run"], report=self.stdout.write)
