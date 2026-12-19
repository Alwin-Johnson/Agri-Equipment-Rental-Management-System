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

from bot.handlers.booking import booking_conversation_handler
from bot.handlers.breakdown import breakdown_conversation_handler
from bot.handlers.confirmation import job_confirmation_action
from bot.handlers.contact import handle_contact
from bot.handlers.diesel import diesel_conversation_handler
from bot.handlers.farmer_records import booking_cancel_action
from bot.handlers.jobs import complete_job_conversation_handler, start_job_conversation_handler
from bot.handlers.language import (
    handle_language_button,
    handle_language_choice,
    language_command,
)
from bot.handlers.location import location_conversation_handler
from bot.handlers.menu import menu_action
from bot.handlers.start import help_command, start
from bot.handlers.tools import (
    overdue_remind_action,
    tool_in_conversation_handler,
    tool_out_conversation_handler,
)

logger = logging.getLogger(__name__)


def build_application(token: str, request=None) -> Application:
    builder = Application.builder().token(token)
    if request is not None:
        builder = builder.request(request).get_updates_request(request)
    application = builder.build()

    # 1. All ConversationHandlers first so their steps and /start /help fallbacks run first.
    application.add_handler(booking_conversation_handler())
    application.add_handler(start_job_conversation_handler())
    application.add_handler(complete_job_conversation_handler())
    application.add_handler(breakdown_conversation_handler())
    application.add_handler(location_conversation_handler())
    application.add_handler(diesel_conversation_handler())
    application.add_handler(tool_out_conversation_handler())
    application.add_handler(tool_in_conversation_handler())

    # 2. Commands outside conversations.
    application.add_handler(
        CommandHandler("start", start, filters=filters.ChatType.PRIVATE)
    )
    application.add_handler(
        CommandHandler("help", help_command, filters=filters.ChatType.PRIVATE)
    )
    application.add_handler(
        CommandHandler("language", language_command, filters=filters.ChatType.PRIVATE)
    )

    # 3. Specific CallbackQueryHandlers before generic menu_action.
    application.add_handler(
        CallbackQueryHandler(handle_language_choice, pattern=r"^lang:(?:en|hi)$")
    )
    application.add_handler(
        CallbackQueryHandler(booking_cancel_action, pattern=r"^bk:cancel(?:_yes|_no)?:\d+$")
    )
    application.add_handler(
        CallbackQueryHandler(job_confirmation_action, pattern=r"^job:(?:ok|bad):\d+$")
    )
    application.add_handler(
        CallbackQueryHandler(overdue_remind_action, pattern=r"^tool:remind:\d+$")
    )

    # 4. Generic menu callbacks.
    application.add_handler(CallbackQueryHandler(menu_action, pattern=r"^menu:"))

    # 5. Contact sharing and onboarding language reply-keyboard buttons.
    application.add_handler(
        MessageHandler(filters.CONTACT & filters.ChatType.PRIVATE, handle_contact)
    )
    application.add_handler(
        MessageHandler(
            filters.Regex(r"^\s*(?:English|हिन्दी)\s*$") & filters.ChatType.PRIVATE,
            handle_language_button,
        )
    )

    application.add_error_handler(on_error)
    return application


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    # Log the exception type only: PTB error messages can embed the bot token,
    # and updates/messages carry personal data. Never log them.
    error = context.error
    logger.error("Telegram bot error: %s", type(error).__name__ if error else "Unknown")
