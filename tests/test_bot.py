import asyncio
import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from django.core.management.base import CommandError
from telegram import Chat, Message, Update, User
from telegram.error import InvalidToken
from telegram.ext import CommandHandler

from bot.app import build_application, on_error
from bot.handlers.start import (
    CONTACT_REQUEST_HI,
    MENU_PROMPT_HI,
    WELCOME_EN,
    WELCOME_HI,
    help_command,
    start,
    welcome_text,
)
from bot.management.commands import run_telegram_bot as command_module
from bot.services import identity


def make_update(chat_type="private", language_code="en", text="/start"):
    chat = Chat(id=111 if chat_type == "private" else -100123, type=chat_type)
    user = User(id=555, is_bot=False, first_name="Test", language_code=language_code)
    message = Message(
        message_id=1,
        date=datetime.now(timezone.utc),
        chat=chat,
        from_user=user,
        text=text,
    )
    return Update(update_id=1, message=message)


def make_context():
    context = MagicMock()
    context.bot.send_message = AsyncMock()
    return context


# --- welcome text -----------------------------------------------------------


def test_welcome_text_hindi_for_hi_language_code():
    assert welcome_text("hi") == WELCOME_HI
    assert welcome_text("hi-IN") == WELCOME_HI


def test_welcome_text_english_for_other_or_missing_language_code():
    assert welcome_text("en") == WELCOME_EN
    assert welcome_text("mr") == WELCOME_EN
    assert welcome_text(None) == WELCOME_EN


# --- handlers ---------------------------------------------------------------


def test_start_sends_menu_for_linked_farmer(monkeypatch):
    farmer = SimpleNamespace(preferred_language="hi")
    monkeypatch.setattr(
        identity, "get_linked_account", AsyncMock(return_value=("farmer", farmer))
    )
    update = make_update(language_code="en")
    context = make_context()

    asyncio.run(start(update, context))

    # Welcome uses the farmer's stored preference (hi), not Telegram's language.
    assert context.bot.send_message.call_count == 2
    context.bot.send_message.assert_any_call(chat_id=111, text=WELCOME_HI, reply_markup=None)
    prompt_call = context.bot.send_message.call_args_list[1]
    assert prompt_call.kwargs["chat_id"] == 111
    assert prompt_call.kwargs["text"] == MENU_PROMPT_HI
    assert prompt_call.kwargs["reply_markup"] is not None


def test_start_requests_contact_when_not_linked(monkeypatch):
    monkeypatch.setattr(
        identity, "get_linked_account", AsyncMock(return_value=None)
    )
    update = make_update(language_code="hi")
    context = make_context()

    asyncio.run(start(update, context))

    context.bot.send_message.assert_called_once()
    kwargs = context.bot.send_message.call_args.kwargs
    assert kwargs["chat_id"] == 111
    assert kwargs["text"] == CONTACT_REQUEST_HI
    assert kwargs["reply_markup"].keyboard[0][0].request_contact is True


def test_help_sends_welcome():
    update = make_update(language_code="en", text="/help")
    context = make_context()

    asyncio.run(help_command(update, context))

    context.bot.send_message.assert_called_once_with(chat_id=111, text=WELCOME_EN)


# --- application wiring -----------------------------------------------------


def test_build_application_registers_start_and_help_restricted_to_private_chats():
    application = build_application("123:dummy")

    handlers = application.handlers[0]
    assert len(handlers) == 4  # start, help, contact message, menu callbacks
    command_handlers = [
        handler for handler in handlers if isinstance(handler, CommandHandler)
    ]
    commands = {handler.commands for handler in command_handlers}
    assert commands == {frozenset({"start"}), frozenset({"help"})}

    private_update = make_update(chat_type="private")
    group_update = make_update(chat_type="supergroup")
    for handler in command_handlers:
        assert handler.filters.check_update(private_update)
        assert not handler.filters.check_update(group_update)


def test_build_application_registers_error_handler():
    application = build_application("123:dummy")

    assert on_error in application.error_handlers


# --- management command -----------------------------------------------------


def test_get_bot_token_returns_stripped_token(monkeypatch):
    monkeypatch.setattr(command_module, "env", lambda key, default="": "  123:abc  ")

    assert command_module.get_bot_token() == "123:abc"


def test_get_bot_token_treats_blank_as_missing(monkeypatch):
    monkeypatch.setattr(command_module, "env", lambda key, default="": "   ")

    assert command_module.get_bot_token() is None


def test_handle_missing_token_raises_command_error_without_building_app(monkeypatch):
    monkeypatch.setattr(command_module, "get_bot_token", lambda: None)
    build = MagicMock()
    monkeypatch.setattr(command_module, "build_application", build)

    with pytest.raises(CommandError) as excinfo:
        command_module.Command().handle()

    assert "TELEGRAM_BOT_TOKEN" in str(excinfo.value)
    build.assert_not_called()


def test_handle_runs_polling_with_resolved_token(monkeypatch):
    monkeypatch.setattr(command_module, "get_bot_token", lambda: "123:dummy")
    build = MagicMock()
    monkeypatch.setattr(command_module, "build_application", build)

    command_module.Command().handle()

    build.assert_called_once_with("123:dummy")
    build.return_value.run_polling.assert_called_once_with()


def test_handle_wraps_telegram_error_without_leaking_token(monkeypatch, caplog):
    monkeypatch.setattr(command_module, "get_bot_token", lambda: "123:dummy")
    application = MagicMock()
    application.run_polling.side_effect = InvalidToken(
        "The token `123:SECRETVALUE` was rejected by the server."
    )
    monkeypatch.setattr(
        command_module, "build_application", MagicMock(return_value=application)
    )

    with caplog.at_level(logging.ERROR):
        with pytest.raises(CommandError) as excinfo:
            command_module.Command().handle()

    assert "InvalidToken" in str(excinfo.value)
    assert "SECRETVALUE" not in str(excinfo.value)
    assert "SECRETVALUE" not in caplog.text


# --- error handler ----------------------------------------------------------


def test_error_handler_logs_exception_type_only(caplog):
    context = SimpleNamespace(
        error=RuntimeError("SECRET message from chat 9000000001")
    )

    with caplog.at_level(logging.ERROR):
        asyncio.run(on_error(None, context))

    assert "RuntimeError" in caplog.text
    assert "SECRET" not in caplog.text
    assert "9000000001" not in caplog.text
