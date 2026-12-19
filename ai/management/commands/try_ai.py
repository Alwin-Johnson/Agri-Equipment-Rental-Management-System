"""Run the AI on files from disk: uv run python manage.py try_ai note1.ogg meter.jpg"""
from pathlib import Path

from django.core.management.base import BaseCommand

from ai.ai import read_hour_meter, voice_to_booking


class Command(BaseCommand):
    help = "Send Telegram voice notes (.ogg) / hour-meter photos (.jpg) through the AI and print the result."

    def add_arguments(self, parser):
        parser.add_argument("files", nargs="+")

    def handle(self, *args, **options):
        for name in options["files"]:
            data = Path(name).read_bytes()
            is_photo = name.lower().endswith((".jpg", ".jpeg"))
            result = read_hour_meter(data) if is_photo else voice_to_booking(data)
            self.stdout.write(f"{name}: {result}")
