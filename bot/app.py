"""Composition root for the KhetSaathi Telegram bot: handler registration and error handling."""

import logging

from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from bot.handlers.booking import booking_cancel_action, booking_conversation_handler
from bot.handlers.contact import handle_contact
from bot.handlers.menu import menu_action
from bot.handlers.start import help_command, start

logger = logging.getLogger(__name__)


def build_application(token: str) -> Application:
    application = Application.builder().token(token).build()
    application.add_handler(
        CommandHandler("start", start, filters=filters.ChatType.PRIVATE)
    )
    application.add_handler(
        CommandHandler("help", help_command, filters=filters.ChatType.PRIVATE)
    )
    application.add_handler(
        MessageHandler(filters.CONTACT & filters.ChatType.PRIVATE, handle_contact)
    )
    application.add_handler(booking_conversation_handler())
    application.add_handler(CallbackQueryHandler(menu_action, pattern=r"^menu:"))
    application.add_handler(
        CallbackQueryHandler(booking_cancel_action, pattern=r"^bk:cancel(?:_yes|_no)?:\d+$")
    )
    application.add_error_handler(on_error)
    return application


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    # Log the exception type only: PTB error messages can embed the bot token,
    # and updates/messages carry personal data. Never log them.
    error = context.error
    logger.error("Telegram bot error: %s", type(error).__name__ if error else "Unknown")
