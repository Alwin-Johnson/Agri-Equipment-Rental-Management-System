"""Run the KhetSaathi Telegram bot with long polling."""

import logging

from django.core.management.base import BaseCommand, CommandError
from telegram.error import TelegramError

from bot.app import build_application
from config.settings import env

def get_bot_token() -> str | None:
    token = env("TELEGRAM_BOT_TOKEN", default="").strip()
    return token or None


class Command(BaseCommand):
    help = "Run the KhetSaathi Telegram bot using long polling."

    def handle(self, *args: object, **options: object) -> None:
        token = get_bot_token()
        if token is None:
            raise CommandError(
                "TELEGRAM_BOT_TOKEN is missing or empty. "
                "Copy .env.example to .env and set TELEGRAM_BOT_TOKEN."
            )

        # Polling exceptions can include token-bearing URLs. SQL debug logs
        # can contain contact data. Keep the bot's type-only error handler.
        libraries = ("telegram", "httpx", "httpcore", "django.db.backends")
        previous_levels = {logging.getLogger(name): logging.getLogger(name).level for name in libraries}

        self.stdout.write("KhetSaathi bot is running (long polling). Press Ctrl+C to stop.")
        try:
            for logger in previous_levels:
                logger.setLevel(logging.CRITICAL + 1)
            application = build_application(token)
            application.run_polling()
        except TelegramError as exc:
            # Exception messages may embed the token, so report the type only and
            # suppress the chained cause (it would leak under --traceback).
            raise CommandError(
                f"Telegram bot failed: {type(exc).__name__}. "
                "Check TELEGRAM_BOT_TOKEN in .env."
            ) from None
        finally:
            for logger, level in previous_levels.items():
                logger.setLevel(level)
