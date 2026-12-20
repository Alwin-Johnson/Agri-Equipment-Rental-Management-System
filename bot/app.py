"""Composition root for the KhetSaathi Telegram bot: handler registration and error handling."""

import logging

from telegram import Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)

from bot.handlers.booking import booking_conversation_handler
from bot.handlers.confirmation import job_confirmation_action, job_follow_up_action
from bot.handlers.contact import handle_contact
from bot.handlers.register import register_conversation_handler
from bot.handlers.farmer_records import booking_cancel_action, send_bill_pdf, send_statement_pdf
from bot.handlers.language import (
    handle_language_button,
    handle_language_choice,
    language_command,
)
from bot.handlers.mechanic import breakdown_ack_action
from bot.handlers.menu import menu_action, operator_portal_action
from bot.handlers.tool_rental import my_tools_action, tool_rent_action
from bot.handlers.start import GREETING_FILTER, help_command, start
from bot.services.screen import track_update

logger = logging.getLogger(__name__)


def build_application(token: str, request=None) -> Application:
    builder = Application.builder().token(token)
    if request is not None:
        builder = builder.request(request).get_updates_request(request)
    application = builder.build()

    # 0. Remember which message was tapped so handlers can edit it in place (see bot/services/screen.py).
    application.add_handler(TypeHandler(Update, track_update), group=-1)

    # 1. All ConversationHandlers first so their steps and /start /help fallbacks run first.
    application.add_handler(booking_conversation_handler())
    application.add_handler(register_conversation_handler())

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
    application.add_handler(CallbackQueryHandler(send_bill_pdf, pattern=r"^bill:pdf:\d+$"))
    application.add_handler(CallbackQueryHandler(send_statement_pdf, pattern=r"^bill:statement$"))
    application.add_handler(
        CallbackQueryHandler(job_confirmation_action, pattern=r"^job:(?:ok|bad):\d+$")
    )
    application.add_handler(
        CallbackQueryHandler(job_follow_up_action, pattern=r"^job:follow(?:_yes)?:\d+$")
    )
    application.add_handler(CallbackQueryHandler(breakdown_ack_action, pattern=r"^brk:ack:\d+$"))
    application.add_handler(CallbackQueryHandler(tool_rent_action, pattern=r"^(?:menu:tools|trent:(?:kind|when|days|save):)"))
    application.add_handler(CallbackQueryHandler(my_tools_action, pattern=r"^(?:menu:mytools|trent:cxy?:\d+$)"))
    # 4. Generic menu callbacks.
    application.add_handler(CallbackQueryHandler(menu_action, pattern=r"^menu:"))
    application.add_handler(CallbackQueryHandler(operator_portal_action, pattern=r"^(?:op:|dsl:|tool:|loc:)"))

    # Greetings run /start (inside the booking conversation they are its /start fallback).
    application.add_handler(MessageHandler(GREETING_FILTER, start))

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
