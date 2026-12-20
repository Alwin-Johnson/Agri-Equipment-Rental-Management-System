import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from asgiref.sync import async_to_sync
from django.core.management.base import CommandError
from django.db import connections
from telegram import CallbackQuery, Chat, Contact, Message, MessageEntity, Update, User, Voice
from telegram.error import InvalidToken
from telegram.ext import CallbackQueryHandler, CommandHandler, ConversationHandler, MessageHandler

from ai import ai
from billing.models import Bill, BillLine, Payment
from bookings.models import Booking
from bot.app import build_application, on_error
from bot.handlers.farmer_records import booking_cancel_action
from bot.handlers.contact import handle_contact
from bot.handlers.menu import COMING_SOON_EN, COMING_SOON_HI, menu_action, operator_portal_action
from bot.handlers.start import (
    CONTACT_REQUEST_EN,
    CONTACT_REQUEST_HI,
    MENU_PROMPT_HI,
    PORTAL_HI,
    WELCOME_EN,
    WELCOME_HI,
    help_command,
    start,
    welcome_text,
)
from bot.keyboards import FARMER_BUTTONS
from bot.management.commands import run_telegram_bot as command_module
from bot.services import identity, voice as voice_service
from core.models import District, Farmer, Machine, MachineType, Operator, Village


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


def test_help_sends_welcome(monkeypatch):
    monkeypatch.setattr(identity, "get_linked_account", AsyncMock(return_value=None))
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
    monkeypatch.setattr(identity, "link_mechanic_by_phone", AsyncMock(return_value=(identity.NOT_FOUND, None)))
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
@pytest.mark.parametrize("payload", ["menu:help", "menu:language", "menu:unknown"])
def test_registered_menu_button_answers_and_replies(monkeypatch, language, payload):
    monkeypatch.setattr(identity, "get_linked_account", AsyncMock(return_value=None))
    application = build_application("123:dummy")
    handler = next(
        item
        for item in application.handlers[0]
        if isinstance(item, CallbackQueryHandler) and item.callback is menu_action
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
    if payload == "menu:language":
        kwargs = context.bot.send_message.call_args.kwargs
        assert kwargs["chat_id"] == 111
        assert kwargs["reply_markup"].inline_keyboard[0][0].callback_data == "lang:en"
        return
    if payload == "menu:help":
        expected = WELCOME_HI if language == "hi" else WELCOME_EN
    else:
        expected = COMING_SOON_HI if language == "hi" else COMING_SOON_EN
    kwargs = context.bot.send_message.call_args.kwargs
    assert (kwargs["chat_id"], kwargs["text"]) == (111, expected)
    assert kwargs["reply_markup"].inline_keyboard[0][0].callback_data == "menu:home"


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


def test_build_application_registers_start_and_help_restricted_to_private_chats(settings):
    settings.BOT_CONVERSATION_TIMEOUT_MINUTES = 7
    application = build_application("123:dummy")

    handlers = application.handlers[0]
    conv_indices = [i for i, h in enumerate(handlers) if isinstance(h, ConversationHandler)]
    cb_indices = [i for i, h in enumerate(handlers) if isinstance(h, CallbackQueryHandler)]
    menu_index = next(
        i for i, h in enumerate(handlers)
        if isinstance(h, CallbackQueryHandler) and h.callback is menu_action
    )
    msg_indices = [i for i, h in enumerate(handlers) if isinstance(h, MessageHandler)]
    assert len(conv_indices) == 2  # booking and registration
    assert all(handlers[i].conversation_timeout == timedelta(minutes=7) for i in conv_indices)
    assert max(conv_indices) < min(cb_indices)
    assert all(i <= menu_index for i in cb_indices if handlers[i].callback is not operator_portal_action)
    assert menu_index < min(msg_indices)

    command_handlers = [
        handler for handler in handlers if isinstance(handler, CommandHandler)
    ]
    commands = {handler.commands for handler in command_handlers}
    assert commands == {frozenset({"start"}), frozenset({"help"}), frozenset({"language"})}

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


# --- booking flow, my bookings, bills ---------------------------------------


def make_callback_update(data: str, update_id: int = 10, chat_id: int = 111, language_code: str = "hi"):
    chat = Chat(id=chat_id, type="private")
    user = User(id=555, is_bot=False, first_name="Test", language_code=language_code)
    message = Message(
        message_id=update_id, date=datetime.now(timezone.utc), chat=chat, from_user=user, text="btn",
    )
    query = CallbackQuery(f"cb-{update_id}", user, "chat", message=message, data=data)
    return Update(update_id=update_id, callback_query=query)


def make_command_update(command: str = "/cancel", chat_id: int = 111, language_code: str = "hi"):
    chat = Chat(id=chat_id, type="private")
    user = User(id=555, is_bot=False, first_name="Test", language_code=language_code)
    message = Message(
        message_id=2,
        date=datetime.now(timezone.utc),
        chat=chat,
        from_user=user,
        text=command,
        entities=[MessageEntity(MessageEntity.BOT_COMMAND, 0, len(command))],
    )
    return Update(update_id=2, message=message)


async def dispatch_update(application, update, context):
    if update.message is not None:
        update.message.set_bot(SimpleNamespace(username="khetsaathi_bot"))
    for handler in application.handlers[0]:
        check = handler.check_update(update)
        if check is not None and check is not False:
            return await handler.handle_update(update, application, check, context)
    return None


@pytest.mark.django_db(transaction=True)
def test_booking_conversation_full_flow_with_devanagari_and_invalid_area(monkeypatch, farmer, machine_type):
    farmer.telegram_chat_id = 111
    farmer.preferred_language = Farmer.Language.HINDI
    farmer.save(update_fields=["telegram_chat_id", "preferred_language"])

    MachineType.objects.filter(pk=machine_type.pk).update(
        name="Tractor + Rotavator", billing_unit=MachineType.BillingUnit.HOUR, rate=Decimal("1000.00"),
    )
    machine_type.refresh_from_db()
    Machine.objects.create(name="Tractor 1", machine_type=machine_type)
    other_village = Village.objects.create(name="Mhow", district=farmer.village.district)
    other_district = District.objects.create(name="Dewas", bigha_to_acre=Decimal("0.5000"))
    Village.objects.create(name="Sonkatch", district=other_district)

    monkeypatch.setattr(CallbackQuery, "answer", AsyncMock())
    application = build_application("123:dummy")
    context = make_context()

    # Step 1: menu:book -> machine types
    async_to_sync(dispatch_update)(application, make_callback_update("menu:book", 1), context)
    mt_reply = context.bot.send_message.call_args.kwargs
    mt_labels = [btn.text for row in mt_reply["reply_markup"].inline_keyboard for btn in row]
    assert any("Tractor + Rotavator: ₹1,000/घंटा" in label for label in mt_labels)

    # Step 2: pick machine type -> farmer's own village appears first + Change district button
    async_to_sync(dispatch_update)(application, make_callback_update(f"book:mt:{machine_type.pk}", 2), context)
    vil_reply = context.bot.send_message.call_args.kwargs
    vil_labels = [btn.text for row in vil_reply["reply_markup"].inline_keyboard for btn in row]
    assert vil_labels[0] == farmer.village.name
    assert other_village.name in vil_labels
    assert "जिला बदलें" in vil_labels

    # Step 3: pick village -> area unit -> enter invalid areas -> Devanagari २,५
    async_to_sync(dispatch_update)(application, make_callback_update(f"book:vil:{farmer.village_id}", 3), context)
    unit_labels = [btn.text for row in context.bot.send_message.call_args.kwargs["reply_markup"].inline_keyboard for btn in row]
    assert set(unit_labels) == {"बीघा", "एकड़", "◀ वापस", "रद्द करें"}

    async_to_sync(dispatch_update)(application, make_callback_update("book:unit:BIGHA", 4), context)
    for bad in ("0", "-3", "abc"):
        context.bot.send_message.reset_mock()
        async_to_sync(dispatch_update)(application, make_update(text=bad), context)
        assert "नंबर" in context.bot.send_message.call_args.kwargs["text"]

    async_to_sync(dispatch_update)(application, make_update(text="२,५"), context)
    crop_reply = context.bot.send_message.call_args.kwargs
    crop_buttons = [btn.callback_data for row in crop_reply["reply_markup"].inline_keyboard for btn in row]
    assert "book:crop:skip" in crop_buttons and "book:crop:pick:0" in crop_buttons
    assert "सोयाबीन" in [btn.text for row in crop_reply["reply_markup"].inline_keyboard for btn in row]

    async_to_sync(dispatch_update)(application, make_update(text="गेहूँ"), context)
    when_labels = [btn.text for row in context.bot.send_message.call_args.kwargs["reply_markup"].inline_keyboard for btn in row]
    assert "आज" in when_labels and "तारीख लिखें" in when_labels

    # Step 4: choose Tomorrow -> summary with acres + rate
    async_to_sync(dispatch_update)(application, make_callback_update("book:when:tomorrow", 5), context)
    summary_call = context.bot.send_message.call_args.kwargs
    assert "1.55 एकड़" in summary_call["text"]
    assert "₹1,000" in summary_call["text"]
    assert "गेहूँ" in summary_call["text"]

    # Step 5: confirm -> booking created + Hindi confirmation + farmer menu shown
    context.bot.send_message.reset_mock()
    async_to_sync(dispatch_update)(application, make_callback_update("book:confirm", 6), context)

    booking = Booking.objects.get()
    assert booking.farmer == farmer
    assert booking.area_unit == Booking.AreaUnit.BIGHA
    assert booking.area_value == Decimal("2.50")
    assert booking.area_acres == Decimal("1.55")
    assert booking.crop == "गेहूँ"
    assert booking.source == Booking.Source.TELEGRAM_BUTTONS
    assert booking.status == Booking.Status.REQUESTED

    assert context.bot.send_message.call_count == 2
    confirm_text = context.bot.send_message.call_args_list[0].kwargs["text"]
    assert confirm_text == f"बुकिंग मिल गई! नंबर #{booking.pk}। ऑफिस मशीन तय करके आपको संदेश भेजेगा।"
    menu_call = context.bot.send_message.call_args_list[1].kwargs
    assert menu_call["reply_markup"].inline_keyboard


@pytest.mark.django_db(transaction=True)
def test_booking_conversation_cancel_command_and_unlinked_chat(monkeypatch, farmer, machine_type):
    Machine.objects.create(name="Seed drill 1", machine_type=machine_type)
    monkeypatch.setattr(CallbackQuery, "answer", AsyncMock())
    application = build_application("123:dummy")

    # Unlinked chat cannot book; gets share-contact flow.
    unlinked_ctx = make_context()
    async_to_sync(dispatch_update)(application, make_callback_update("menu:book", 1), unlinked_ctx)
    assert unlinked_ctx.bot.send_message.call_args.kwargs["reply_markup"].keyboard[0][0].request_contact is True
    assert not Booking.objects.exists()

    # Linked operator also cannot book as a farmer; gets share-contact flow.
    Operator.objects.create(name="Op", phone="9000000088", hourly_pay=200, telegram_chat_id=222)
    op_ctx = make_context()
    async_to_sync(dispatch_update)(application, make_callback_update("menu:book", 10, chat_id=222), op_ctx)
    assert op_ctx.bot.send_message.call_args.kwargs["reply_markup"].keyboard[0][0].request_contact is True
    assert not Booking.objects.exists()

    # Linked farmer starts booking then sends /cancel.
    farmer.telegram_chat_id = 111
    farmer.save(update_fields=["telegram_chat_id"])
    ctx = make_context()
    async_to_sync(dispatch_update)(application, make_callback_update("menu:book", 2), ctx)
    assert "booking" in ctx.user_data

    async_to_sync(dispatch_update)(application, make_command_update("/cancel"), ctx)
    assert "booking" not in ctx.user_data
    assert "रद्द" in ctx.bot.send_message.call_args.kwargs["text"]
    assert not Booking.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_booking_conversation_district_switch_custom_date_and_change(monkeypatch, farmer, machine_type):
    farmer.telegram_chat_id = 111
    farmer.preferred_language = Farmer.Language.ENGLISH
    farmer.save(update_fields=["telegram_chat_id", "preferred_language"])
    Machine.objects.create(name="Seed drill 1", machine_type=machine_type)
    dewas = District.objects.create(name="Dewas", bigha_to_acre=Decimal("0.5000"))
    sonkatch = Village.objects.create(name="Sonkatch", district=dewas)

    monkeypatch.setattr(CallbackQuery, "answer", AsyncMock())
    application = build_application("123:dummy")
    ctx = make_context()

    async_to_sync(dispatch_update)(application, make_callback_update("menu:book", 1), ctx)
    async_to_sync(dispatch_update)(application, make_callback_update(f"book:mt:{machine_type.pk}", 2), ctx)
    async_to_sync(dispatch_update)(application, make_callback_update("book:districts", 3), ctx)
    async_to_sync(dispatch_update)(application, make_callback_update(f"book:dist:{dewas.pk}", 4), ctx)
    async_to_sync(dispatch_update)(application, make_callback_update(f"book:vil:{sonkatch.pk}", 5), ctx)
    async_to_sync(dispatch_update)(application, make_callback_update("book:unit:ACRE", 6), ctx)
    async_to_sync(dispatch_update)(application, make_update(text="4"), ctx)
    async_to_sync(dispatch_update)(application, make_callback_update("book:crop:skip", 7), ctx)
    async_to_sync(dispatch_update)(application, make_callback_update("book:when:custom", 8), ctx)

    # Invalid date re-asks
    async_to_sync(dispatch_update)(application, make_update(text="31-02"), ctx)
    assert "valid date" in ctx.bot.send_message.call_args.kwargs["text"]

    # Valid custom date within 60 days
    from django.utils import timezone as dj_tz
    target_date = dj_tz.localdate(dj_tz.now(), dj_tz.get_default_timezone()) + timedelta(days=5)
    async_to_sync(dispatch_update)(application, make_update(text=target_date.strftime("%d/%m")), ctx)
    assert "Sonkatch" in ctx.bot.send_message.call_args.kwargs["text"]

    # Tap Change -> one button per field plus back to summary
    async_to_sync(dispatch_update)(application, make_callback_update("book:change", 8), ctx)
    edit_buttons = [
        btn.callback_data for row in ctx.bot.send_message.call_args.kwargs["reply_markup"].inline_keyboard for btn in row
    ]
    assert edit_buttons == [
        "book:edit:mt", "book:edit:vil", "book:edit:area", "book:edit:crop", "book:edit:when", "book:edit:back",
    ]
    async_to_sync(dispatch_update)(application, make_callback_update("book:edit:back", 9), ctx)
    assert "Sonkatch" in ctx.bot.send_message.call_args.kwargs["text"]

    # Tap inline Cancel button -> ends conversation
    async_to_sync(dispatch_update)(application, make_callback_update("book:cancel", 9), ctx)
    assert "booking" not in ctx.user_data
    assert "cancelled" in ctx.bot.send_message.call_args.kwargs["text"].lower()
    assert not Booking.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_unknown_number_can_register_as_a_new_farmer(monkeypatch, village):
    monkeypatch.setattr(CallbackQuery, "answer", AsyncMock())
    application = build_application("123:dummy")
    ctx = make_context()

    def send(update):
        async_to_sync(dispatch_update)(application, update, ctx)
        return ctx.bot.send_message.call_args.kwargs

    asked = send(make_update(text=None, contact=Contact("+91 98765-43210", "Test", user_id=555)))
    assert "register now" in asked["text"] and "******3210" in asked["text"]
    assert [b.callback_data for b in asked["reply_markup"].inline_keyboard[0]] == ["reg:yes", "reg:no"]

    assert "What is your name" in send(make_callback_update("reg:yes", 2, language_code="en"))["text"]
    assert "full name" in send(make_update(text="12"))["text"]
    villages = send(make_update(text="  Ramesh   Patel "))
    assert "Which village" in villages["text"]  # one district, so it goes straight to its villages
    send(make_callback_update(f"reg:vil:{village.pk}", 3, language_code="en"))

    farmer = Farmer.objects.get(phone="9876543210")
    assert (farmer.name, farmer.village, farmer.telegram_chat_id, farmer.preferred_language) == ("Ramesh Patel", village, 111, "en")
    texts = [call.kwargs["text"] for call in ctx.bot.send_message.call_args_list]
    assert any("You're registered, Ramesh Patel" in text for text in texts)


def test_unknown_number_can_decline_registration(monkeypatch, village):
    monkeypatch.setattr(CallbackQuery, "answer", AsyncMock())
    application = build_application("123:dummy")
    ctx = make_context()
    async_to_sync(dispatch_update)(application, make_update(text=None, contact=Contact("9876543210", "Test", user_id=555)), ctx)
    async_to_sync(dispatch_update)(application, make_callback_update("reg:no", 2, language_code="en"), ctx)
    assert "Ask the office" in ctx.bot.send_message.call_args.kwargs["text"]
    assert not Farmer.objects.filter(phone="9876543210").exists()


def test_registering_links_to_a_record_the_office_added_meanwhile(village):
    Farmer.objects.create(name="Office copy", phone="9876543210", village=village)
    outcome, record = identity._register_farmer(111, "+919876543210", "Ramesh", village.pk, "hi")
    assert outcome == identity.LINKED and record.name == "Office copy" and record.telegram_chat_id == 111
    assert Farmer.objects.count() == 1


def test_returning_farmer_picks_a_saved_field_instead_of_retyping_it(monkeypatch, farmer, machine_type):
    farmer.telegram_chat_id = 111
    farmer.preferred_language = Farmer.Language.ENGLISH
    farmer.save(update_fields=["telegram_chat_id", "preferred_language"])
    Machine.objects.create(name="Seed drill 1", machine_type=machine_type)
    old = Booking.objects.create(
        farmer=farmer, machine_type=machine_type, village=farmer.village, area_value=Decimal("12"),
        area_unit=Booking.AreaUnit.BIGHA, preferred_from=date(2026, 6, 1), preferred_to=date(2026, 6, 2),
    )

    monkeypatch.setattr(CallbackQuery, "answer", AsyncMock())
    application = build_application("123:dummy")
    ctx = make_context()

    def send(update):
        async_to_sync(dispatch_update)(application, update, ctx)
        return ctx.bot.send_message.call_args.kwargs

    send(make_callback_update("menu:book", 1))
    prompt = send(make_callback_update(f"book:mt:{machine_type.pk}", 2))
    assert "saved fields" in prompt["text"]
    buttons = [b.text for row in prompt["reply_markup"].inline_keyboard for b in row]
    assert "Simrol · 12 bigha" in buttons and "➕ New field" in buttons

    # The saved field skips the village and area steps.
    assert "crop" in send(make_callback_update(f"book:field:{old.field_id}", 3))["text"]
    send(make_update(text="Soybean"))
    summary = send(make_callback_update("book:when:tomorrow", 4))["text"]
    assert "12 Bigha (7.44 acres)" in summary

    # Back from the village step after New field returns to the saved fields.
    send(make_callback_update("book:change", 5))
    send(make_callback_update("book:edit:back", 6))
    send(make_callback_update("menu:book", 7))
    send(make_callback_update(f"book:mt:{machine_type.pk}", 8))
    assert "village" in send(make_callback_update("book:field:new", 9))["text"]
    assert "saved fields" in send(make_callback_update("book:back", 10))["text"]


def test_booking_edit_one_field_returns_to_summary_and_keeps_the_rest(monkeypatch, farmer, machine_type):
    farmer.telegram_chat_id = 111
    farmer.preferred_language = Farmer.Language.ENGLISH
    farmer.save(update_fields=["telegram_chat_id", "preferred_language"])
    Machine.objects.create(name="Seed drill 1", machine_type=machine_type)
    plough = MachineType.objects.create(
        name="Plough", code="plough", billing_unit=MachineType.BillingUnit.ACRE, rate=Decimal("800.00"),
    )
    Machine.objects.create(name="Plough 1", machine_type=plough)

    monkeypatch.setattr(CallbackQuery, "answer", AsyncMock())
    application = build_application("123:dummy")
    ctx = make_context()

    def send(update):
        async_to_sync(dispatch_update)(application, update, ctx)
        return ctx.bot.send_message.call_args.kwargs["text"]

    send(make_callback_update("menu:book", 1))
    send(make_callback_update(f"book:mt:{machine_type.pk}", 2))
    send(make_callback_update(f"book:vil:{farmer.village.pk}", 3))
    send(make_callback_update("book:unit:ACRE", 4))
    send(make_update(text="4"))
    send(make_callback_update("book:crop:pick:1", 8))  # Wheat button
    summary = send(make_callback_update("book:when:tomorrow", 5))
    assert "4 Acre (4 acres)" in summary and "₹2,000" in summary

    # Edit only the area: unit, then value, then straight back to the summary.
    send(make_callback_update("book:change", 6))
    assert "area unit" in send(make_callback_update("book:edit:area", 7))
    send(make_callback_update("book:unit:BIGHA", 8))
    summary = send(make_update(text="2"))
    assert "Please confirm" in summary
    assert "2 Bigha (1.24 acres)" in summary
    assert "Seed drill" in summary and "Simrol" in summary and "Wheat" in summary
    assert "₹620" in summary

    # Changing the area still enforces the acre limit (default 200 acres).
    send(make_callback_update("book:change", 9))
    send(make_callback_update("book:edit:area", 10))
    send(make_callback_update("book:unit:ACRE", 11))
    assert "cannot be more than" in send(make_update(text="500"))
    send(make_update(text="2"))

    # Editing the machine type recomputes the estimate.
    send(make_callback_update("book:change", 12))
    send(make_callback_update("book:edit:mt", 13))
    summary = send(make_callback_update(f"book:mt:{plough.pk}", 14))
    assert "Plough" in summary and "₹1,600" in summary

    send(make_callback_update("book:confirm", 15))
    booking = Booking.objects.get()
    assert booking.machine_type == plough
    assert booking.village == farmer.village
    assert booking.area_unit == Booking.AreaUnit.ACRE
    assert booking.area_acres == Decimal("2.00")
    assert booking.crop == "Wheat"


@pytest.mark.django_db(transaction=True)
def test_my_bookings_lists_and_cancels_with_confirmation(monkeypatch, farmer, machine_type):
    farmer.telegram_chat_id = 111
    farmer.save(update_fields=["telegram_chat_id"])
    other = Farmer.objects.create(name="Other", phone="9000000098", village=farmer.village)

    own_open = Booking.objects.create(
        farmer=farmer, machine_type=machine_type, village=farmer.village,
        area_value=Decimal("2"), area_unit=Booking.AreaUnit.ACRE,
        preferred_from=date(2026, 12, 20), preferred_to=date(2026, 12, 20),
        status=Booking.Status.REQUESTED,
    )
    own_scheduled = Booking.objects.create(
        farmer=farmer, machine_type=machine_type, village=farmer.village,
        area_value=Decimal("3"), area_unit=Booking.AreaUnit.ACRE,
        preferred_from=date(2026, 12, 21), preferred_to=date(2026, 12, 21),
        status=Booking.Status.SCHEDULED,
    )
    other_open = Booking.objects.create(
        farmer=other, machine_type=machine_type, village=farmer.village,
        area_value=Decimal("4"), area_unit=Booking.AreaUnit.ACRE,
        preferred_from=date(2026, 12, 22), preferred_to=date(2026, 12, 22),
        status=Booking.Status.REQUESTED,
    )

    monkeypatch.setattr(CallbackQuery, "answer", AsyncMock())
    application = build_application("123:dummy")
    context = make_context()

    async_to_sync(dispatch_update)(application, make_callback_update("menu:bookings", 1), context)
    reply = context.bot.send_message.call_args.kwargs
    assert f"#{own_open.pk}" in reply["text"]
    assert f"#{own_scheduled.pk}" in reply["text"]
    assert f"#{other_open.pk}" not in reply["text"]
    button_callbacks = [btn.callback_data for row in reply["reply_markup"].inline_keyboard for btn in row]
    assert button_callbacks == [f"bk:cancel:{own_open.pk}", "menu:home"]

    # Cannot cancel another farmer's booking ID even if forged.
    async_to_sync(dispatch_update)(application, make_callback_update(f"bk:cancel_yes:{other_open.pk}", 2), context)
    other_open.refresh_from_db()
    assert other_open.status == Booking.Status.REQUESTED

    # Confirming own booking cancel asks Yes/No, then cancels on Yes.
    async_to_sync(dispatch_update)(application, make_callback_update(f"bk:cancel:{own_open.pk}", 3), context)
    confirm_buttons = [btn.callback_data for row in context.bot.send_message.call_args.kwargs["reply_markup"].inline_keyboard for btn in row]
    assert confirm_buttons == [f"bk:cancel_yes:{own_open.pk}", f"bk:cancel_no:{own_open.pk}", "menu:bookings"]

    async_to_sync(dispatch_update)(application, make_callback_update(f"bk:cancel_yes:{own_open.pk}", 4), context)
    own_open.refresh_from_db()
    assert own_open.status == Booking.Status.CANCELLED


@pytest.mark.django_db(transaction=True)
def test_bills_menu_lists_unpaid_bills_and_upi_vpa(monkeypatch, farmer, settings):
    farmer.telegram_chat_id = 111
    farmer.save(update_fields=["telegram_chat_id"])
    settings.UPI_VPA = "dharti@upi"

    unpaid = Bill.objects.create(
        farmer=farmer, issued_on=date(2026, 12, 10), due_date=date(2026, 12, 25), status=Bill.Status.PARTLY_PAID,
    )
    BillLine.objects.create(
        bill=unpaid, description="Seed drill", quantity=Decimal("4"), unit=BillLine.Unit.ACRE, rate=Decimal("500"),
    )
    Payment.objects.create(
        bill=unpaid, amount=Decimal("500"), method=Payment.Method.CASH, paid_at=datetime(2026, 12, 11, tzinfo=timezone.utc),
    )

    paid = Bill.objects.create(
        farmer=farmer, issued_on=date(2026, 12, 1), due_date=date(2026, 12, 5), status=Bill.Status.PAID,
    )
    BillLine.objects.create(
        bill=paid, description="Old work", quantity=Decimal("1"), unit=BillLine.Unit.ACRE, rate=Decimal("500"),
    )

    monkeypatch.setattr(CallbackQuery, "answer", AsyncMock())
    application = build_application("123:dummy")
    context = make_context()

    async_to_sync(dispatch_update)(application, make_callback_update("menu:bills", 1), context)
    text = context.bot.send_message.call_args.kwargs["text"]
    assert unpaid.number in text
    assert "₹1,500" in text
    assert "25/12/2026" in text
    assert "dharti@upi" in text
    assert paid.number not in text


# --- language selection, book:start, /start escape, voice booking -----------


@pytest.mark.django_db(transaction=True)
def test_language_command_and_menus_show_language_and_help(monkeypatch, farmer):
    farmer.telegram_chat_id = 111
    farmer.preferred_language = Farmer.Language.HINDI
    farmer.save(update_fields=["telegram_chat_id", "preferred_language"])

    monkeypatch.setattr(CallbackQuery, "answer", AsyncMock())
    application = build_application("123:dummy")
    ctx = make_context()

    # Farmer menu includes Language and Help buttons.
    async_to_sync(dispatch_update)(application, make_command_update("/start"), ctx)
    menu_callbacks = [
        btn.callback_data
        for row in ctx.bot.send_message.call_args.kwargs["reply_markup"].inline_keyboard
        for btn in row
    ]
    assert "menu:language" in menu_callbacks
    assert "menu:help" in menu_callbacks

    # /language shows English and हिन्दी options; picking English saves to Farmer.
    async_to_sync(dispatch_update)(application, make_command_update("/language"), ctx)
    lang_buttons = [
        btn.callback_data
        for row in ctx.bot.send_message.call_args.kwargs["reply_markup"].inline_keyboard
        for btn in row
    ]
    assert lang_buttons == ["lang:en", "lang:hi", "menu:home"]

    async_to_sync(dispatch_update)(application, make_callback_update("lang:en", 2), ctx)
    farmer.refresh_from_db()
    assert farmer.preferred_language == Farmer.Language.ENGLISH
    assert ctx.user_data["lang"] == "en"

    # Operators have no Telegram menu any more: /start points them to the web portal.
    Operator.objects.create(name="Op", phone="9000000077", hourly_pay=200, telegram_chat_id=222)
    op_ctx = make_context()
    async_to_sync(dispatch_update)(application, make_command_update("/start", chat_id=222), op_ctx)
    assert op_ctx.bot.send_message.call_args.kwargs["text"] == PORTAL_HI
    async_to_sync(dispatch_update)(application, make_callback_update("lang:en", 3, chat_id=222), op_ctx)
    assert op_ctx.user_data["lang"] == "en"

    # Unlinked onboarding text button "English" updates onboarding view.
    unlinked_ctx = make_context()
    async_to_sync(dispatch_update)(application, make_update(text="English"), unlinked_ctx)
    # make_update uses chat_id=111 (farmer); use an unlinked chat_id=333:
    chat = Chat(id=333, type="private")
    user = User(id=777, is_bot=False, first_name="New", language_code="hi")
    msg = Message(message_id=5, date=datetime.now(timezone.utc), chat=chat, from_user=user, text="English")
    async_to_sync(dispatch_update)(application, Update(update_id=5, message=msg), unlinked_ctx)
    assert unlinked_ctx.user_data["lang"] == "en"


@pytest.mark.django_db(transaction=True)
def test_book_start_entry_and_start_command_mid_conversation_ends_flow(monkeypatch, farmer, machine_type):
    farmer.telegram_chat_id = 111
    farmer.save(update_fields=["telegram_chat_id"])
    Machine.objects.create(name="Seed drill 1", machine_type=machine_type)

    monkeypatch.setattr(CallbackQuery, "answer", AsyncMock())
    application = build_application("123:dummy")
    ctx = make_context()

    async_to_sync(dispatch_update)(application, make_callback_update("book:start", 1), ctx)
    assert "booking" in ctx.user_data
    assert "मशीन" in ctx.bot.send_message.call_args.kwargs["text"]

    # /start mid-conversation ends the booking flow and shows the menu.
    ctx.bot.send_message.reset_mock()
    async_to_sync(dispatch_update)(application, make_command_update("/start"), ctx)
    assert "booking" not in ctx.user_data
    assert ctx.bot.send_message.call_count == 2
    assert ctx.bot.send_message.call_args_list[1].kwargs["reply_markup"].inline_keyboard

    # After ending, tapping menu:help works normally instead of being trapped in conversation.
    ctx.bot.send_message.reset_mock()
    async_to_sync(dispatch_update)(application, make_callback_update("menu:help", 2), ctx)
    assert WELCOME_HI in ctx.bot.send_message.call_args.kwargs["text"]


def make_voice_update(chat_id: int = 111, language_code: str = "hi") -> Update:
    chat = Chat(id=chat_id, type="private")
    user = User(id=555, is_bot=False, first_name="Test", language_code=language_code)
    voice = Voice(file_id="voice-1", file_unique_id="vu-1", duration=3)
    msg = Message(
        message_id=20, date=datetime.now(timezone.utc), chat=chat, from_user=user, voice=voice,
    )
    return Update(update_id=20, message=msg)


@pytest.mark.django_db(transaction=True)
def test_voice_booking_prefills_partial_and_full_and_falls_back_on_error(monkeypatch, farmer, machine_type):
    farmer.telegram_chat_id = 111
    farmer.save(update_fields=["telegram_chat_id"])
    farmer.village.voice_aliases = "स्थानीय गाँव"
    farmer.village.save(update_fields=["voice_aliases"])
    machine_type.voice_aliases = "बोनी मशीन"
    machine_type.save(update_fields=["voice_aliases"])
    Machine.objects.create(name="Seed drill 1", machine_type=machine_type)

    fake_file = MagicMock()
    fake_file.download_as_bytearray = AsyncMock(return_value=bytearray(b"ogg-bytes"))
    monkeypatch.setattr(Voice, "get_file", AsyncMock(return_value=fake_file))
    monkeypatch.setattr(CallbackQuery, "answer", AsyncMock())

    application = build_application("123:dummy")
    from django.utils import timezone as dj_tz
    today = dj_tz.localdate(dj_tz.now(), dj_tz.get_default_timezone())

    # Case 1: Full match using aliases configured on the database records.
    monkeypatch.setattr(
        voice_service,
        "voice_to_booking",
        lambda audio: {
            "machine_type_code": "बोनी मशीन",
            "area_value": Decimal("4"),
            "area_unit": "BIGHA",
            "village_name": "स्थानीय गाँव",
            "preferred_from": today + timedelta(days=1),
            "preferred_to": today + timedelta(days=1),
            "raw_message": "कल सिमरोल में 4 बीघा सीड ड्रिल",
        },
    )
    ctx = make_context()
    async_to_sync(dispatch_update)(application, make_voice_update(), ctx)
    # The crop step comes before the summary for voice drafts too (#48).
    async_to_sync(dispatch_update)(application, make_callback_update("book:crop:skip", 19), ctx)
    summary_kwargs = ctx.bot.send_message.call_args.kwargs
    assert "Seed drill" in summary_kwargs["text"]
    assert "Simrol" in summary_kwargs["text"]
    assert any(
        btn.callback_data == "book:confirm"
        for row in summary_kwargs["reply_markup"].inline_keyboard
        for btn in row
    )

    async_to_sync(dispatch_update)(application, make_callback_update("book:confirm", 21), ctx)
    booking = Booking.objects.get()
    assert booking.source == Booking.Source.TELEGRAM_VOICE
    assert booking.raw_message == "कल सिमरोल में 4 बीघा सीड ड्रिल"

    # Case 2: Partial match (missing dates) lands directly on WHEN step.
    monkeypatch.setattr(
        voice_service,
        "voice_to_booking",
        lambda audio: {
            "machine_type_code": "Seed drill",
            "area_value": Decimal("2"),
            "area_unit": "ACRE",
            "village_name": "simrol",
            "preferred_from": None,
            "preferred_to": None,
            "raw_message": "दो एकड़ सीड ड्रिल सिमरोल",
        },
    )
    ctx2 = make_context()
    async_to_sync(dispatch_update)(application, make_voice_update(), ctx2)
    async_to_sync(dispatch_update)(application, make_callback_update("book:crop:skip", 22), ctx2)
    when_buttons = [
        btn.callback_data
        for row in ctx2.bot.send_message.call_args.kwargs["reply_markup"].inline_keyboard
        for btn in row
    ]
    assert "book:when:today" in when_buttons

    # Case 3: AIUnavailable falls back to Hindi+English message and normal button flow.
    def fail_ai(_audio):
        raise ai.AIUnavailable("down")

    monkeypatch.setattr(voice_service, "voice_to_booking", fail_ai)
    ctx3 = make_context()
    async_to_sync(dispatch_update)(application, make_voice_update(), ctx3)
    assert ctx3.bot.send_message.call_count == 2
    assert "आवाज़ समझ नहीं आई" in ctx3.bot.send_message.call_args_list[0].kwargs["text"]
    mt_buttons = [
        btn.callback_data
        for row in ctx3.bot.send_message.call_args_list[1].kwargs["reply_markup"].inline_keyboard
        for btn in row
    ]
    assert f"book:mt:{machine_type.pk}" in mt_buttons


def test_crop_label_is_hindi_only_for_known_crops():
    from bookings.models import crop_label
    assert crop_label("Soybean", hindi=True) == "सोयाबीन"
    assert crop_label("Soybean", hindi=False) == "Soybean"
    assert crop_label("Cotton", hindi=True) == "Cotton"
