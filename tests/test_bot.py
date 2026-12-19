import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from asgiref.sync import async_to_sync
from django.core.management.base import CommandError
from django.db import connections
from telegram import CallbackQuery, Chat, Contact, Message, Update, User
from telegram.error import InvalidToken
from telegram.ext import CallbackQueryHandler, CommandHandler

from bot.app import build_application, on_error
from bot.handlers.contact import handle_contact
from bot.handlers.menu import COMING_SOON_EN, COMING_SOON_HI
from bot.handlers.start import (
    CONTACT_REQUEST_EN,
    CONTACT_REQUEST_HI,
    MENU_PROMPT_HI,
    WELCOME_EN,
    WELCOME_HI,
    help_command,
    start,
    welcome_text,
)
from bot.keyboards import FARMER_BUTTONS, OPERATOR_BUTTONS
from bot.management.commands import run_telegram_bot as command_module
from bot.services import identity
from core.models import Farmer, Operator


def make_update(chat_type="private", language_code="en", text="/start", contact=None):
    chat = Chat(id=111 if chat_type == "private" else -100123, type=chat_type)
    user = User(id=555, is_bot=False, first_name="Test", language_code=language_code)
    message = Message(
        message_id=1,
        date=datetime.now(timezone.utc),
        chat=chat,
        from_user=user,
        text=text,
        contact=contact,
    )
    return Update(update_id=1, message=message)


def make_context():
    context = MagicMock()
    context.bot.send_message = AsyncMock()
    context.user_data = {}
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


@pytest.mark.parametrize(("language", "expected"), [("hi", CONTACT_REQUEST_HI), ("en", CONTACT_REQUEST_EN)])
def test_start_requests_contact_when_not_linked(monkeypatch, language, expected):
    monkeypatch.setattr(
        identity, "get_linked_account", AsyncMock(return_value=None)
    )
    update = make_update(language_code=language)
    context = make_context()

    asyncio.run(start(update, context))

    context.bot.send_message.assert_called_once()
    kwargs = context.bot.send_message.call_args.kwargs
    assert kwargs["chat_id"] == 111
    assert kwargs["text"] == expected
    assert "Tap the button below to share your phone number so we can find your account." in expected
    assert "अपना फ़ोन नंबर साझा करें।" in expected
    assert kwargs["reply_markup"].keyboard[0][0].request_contact is True


def test_help_sends_welcome():
    update = make_update(language_code="en", text="/help")
    context = make_context()

    asyncio.run(help_command(update, context))

    context.bot.send_message.assert_called_once_with(chat_id=111, text=WELCOME_EN)


@pytest.mark.parametrize("user_id", [None, 999])
def test_contact_rejects_unverified_sender(monkeypatch, user_id):
    link = AsyncMock()
    monkeypatch.setattr(identity, "link_by_phone", link)
    update = make_update(contact=Contact("9876543210", "Test", user_id=user_id))
    context = make_context()

    asyncio.run(handle_contact(update, context))

    link.assert_not_awaited()
    reply = context.bot.send_message.call_args.kwargs
    assert "share your own phone number" in reply["text"]
    assert reply["reply_markup"].keyboard[0][0].request_contact


@pytest.mark.parametrize("language", ["en", "hi"])
def test_contact_not_found_masks_number_and_directs_to_office(monkeypatch, language):
    monkeypatch.setattr(identity, "link_by_phone", AsyncMock(return_value=(identity.NOT_FOUND, None)))
    update = make_update(
        language_code=language, contact=Contact("+91 98765-43210", "Test", user_id=555),
    )
    context = make_context()

    asyncio.run(handle_contact(update, context))

    text = context.bot.send_message.call_args.kwargs["text"]
    assert "******3210" in text
    assert "98765" not in text
    assert ("कार्यालय से यह नंबर जोड़ने" if language == "hi" else "ask the office to add this number") in text


@pytest.mark.parametrize("language", ["en", "hi"])
@pytest.mark.parametrize("payload", sorted({entry[2] for entry in FARMER_BUTTONS + OPERATOR_BUTTONS}))
def test_registered_menu_button_answers_and_replies(monkeypatch, language, payload):
    application = build_application("123:dummy")
    handler = next(
        item for item in application.handlers[0] if isinstance(item, CallbackQueryHandler)
    )
    message = make_update().message
    query = CallbackQuery("button", message.from_user, "chat", message=message, data=payload)
    update = Update(update_id=2, callback_query=query)
    answer = AsyncMock()
    monkeypatch.setattr(CallbackQuery, "answer", answer)
    context = make_context()
    context.user_data["lang"] = language

    assert handler.check_update(update)
    asyncio.run(handler.handle_update(update, application, True, context))

    answer.assert_awaited_once_with()
    if payload == "menu:help":
        expected = WELCOME_HI if language == "hi" else WELCOME_EN
    else:
        expected = COMING_SOON_HI if language == "hi" else COMING_SOON_EN
    context.bot.send_message.assert_awaited_once_with(chat_id=111, text=expected)


@pytest.mark.parametrize("raw", ["+91 98765 43210", "919876543210", "09876543210",
                                 "00919876543210", "98765-43210", "9876543210"])
def test_normalize_indian_phone(raw):
    assert identity.normalize_phone(raw) == "9876543210"


@pytest.mark.django_db(transaction=True)
def test_contact_and_start_use_real_async_lookup_for_formatted_farmer(farmer):
    farmer.phone = "+91 98765-43210"
    farmer.save(update_fields=["phone"])
    update = make_update(contact=Contact("00919876543210", "Test", user_id=555))
    context = make_context()

    async_to_sync(handle_contact)(update, context)

    farmer.refresh_from_db()
    assert farmer.telegram_chat_id == 111
    assert context.bot.send_message.await_args.kwargs["text"] == MENU_PROMPT_HI

    context.bot.send_message.reset_mock()
    async_to_sync(start)(make_update(), context)

    assert context.bot.send_message.await_args.kwargs["text"] == MENU_PROMPT_HI
    assert context.bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard


@pytest.mark.django_db
def test_link_rejects_duplicate_normalized_phones_and_another_chats_record(farmer):
    duplicate = Farmer.objects.create(
        name="Duplicate", phone="+919000000001", village=farmer.village,
    )
    assert identity._link_by_phone(111, farmer.phone) == (identity.AMBIGUOUS, None)

    duplicate.phone = "9000000002"
    duplicate.save(update_fields=["phone"])
    farmer.telegram_chat_id = 222
    farmer.save(update_fields=["telegram_chat_id"])
    assert identity._link_by_phone(111, farmer.phone) == (identity.IN_USE, None)


@pytest.mark.django_db
def test_inactive_operator_cannot_link_or_release_existing_chat(farmer):
    operator = Operator.objects.create(
        name="Operator", phone="09000000002", hourly_pay=100, is_active=False,
    )
    assert identity._link_by_phone(111, "9000000002") == (identity.NOT_FOUND, None)

    operator.telegram_chat_id = 111
    operator.save(update_fields=["telegram_chat_id"])
    assert identity._get_linked_account(111) is None
    assert identity._link_by_phone(111, farmer.phone) == (identity.IN_USE, None)
    farmer.refresh_from_db()
    assert farmer.telegram_chat_id is None


@pytest.mark.django_db(transaction=True)
def test_concurrent_contacts_cannot_link_same_chat_across_roles(farmer):
    operator = Operator.objects.create(name="Operator", phone="09000000002", hourly_pay=100)
    ready = Barrier(2, timeout=5)

    def link(phone):
        try:
            ready.wait()
            return identity._link_by_phone(111, phone)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as executor:
        farmer_link = executor.submit(link, farmer.phone)
        operator_link = executor.submit(link, "9000000002")
        outcomes = [farmer_link.result(), operator_link.result()]

    assert {status for status, _ in outcomes} == {identity.LINKED, identity.ALREADY_LINKED}
    assert outcomes[0][1] == outcomes[1][1]
    farmer.refresh_from_db()
    operator.refresh_from_db()
    assert sorted([farmer.telegram_chat_id or 0, operator.telegram_chat_id or 0]) == [0, 111]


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


def test_polling_suppresses_sensitive_library_logs(monkeypatch, caplog):
    monkeypatch.setattr(command_module, "get_bot_token", lambda: "123:dummy")
    application = MagicMock()
    monkeypatch.setattr(command_module, "build_application", MagicMock(return_value=application))

    def poll():
        logging.getLogger("telegram.ext.Updater").critical("Token 123:dummy")
        logging.getLogger("httpx").warning("Token 123:dummy")
        logging.getLogger("httpcore.connection").warning("Token 123:dummy")
        logging.getLogger("django.db.backends").debug("9876543210 Meera Patel")
        logging.getLogger("bot.app").error("Telegram bot error: NetworkError")

    application.run_polling.side_effect = poll
    with caplog.at_level(logging.DEBUG):
        command_module.Command().handle()

    assert "NetworkError" in caplog.text
    assert "123:dummy" not in caplog.text
    assert "9876543210" not in caplog.text
    assert "Meera Patel" not in caplog.text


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
