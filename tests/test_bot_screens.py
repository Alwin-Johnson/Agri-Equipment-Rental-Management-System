"""Edit-in-place screens (bot/services/screen.py) and the Back buttons."""

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from asgiref.sync import async_to_sync
from telegram import (
    CallbackQuery, Chat, ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, Message,
    ReplyKeyboardMarkup, ReplyKeyboardRemove, Update, User,
)
from telegram.error import BadRequest, TelegramError

from bot.services.screen import LAST_PROMPT, show, track_update
from core.models import Farmer, Machine
from tests.test_bot_e2e import FakeTelegramRequest, _drive_app, _inline_callbacks, _UpdateFactory

BOT = User(id=999, is_bot=True, first_name="Bot")
HUMAN = User(id=555, is_bot=False, first_name="Test")
INLINE = InlineKeyboardMarkup([[InlineKeyboardButton("x", callback_data="x")]])


def _tap(message_id=77, chat_id=111, text="old", from_user=BOT):
    chat = Chat(id=chat_id, type="private")
    message = Message(message_id=message_id, date=datetime.now(timezone.utc), chat=chat, from_user=from_user, text=text)
    query = CallbackQuery("cb", HUMAN, "ci", message=message, data="x")
    return Update(update_id=1, callback_query=query)


def _typed(chat_id=111):
    chat = Chat(id=chat_id, type="private")
    message = Message(message_id=5, date=datetime.now(timezone.utc), chat=chat, from_user=HUMAN, text="2.5")
    return Update(update_id=2, message=message)


def _context():
    context = MagicMock()
    context.chat_data = {}
    context.bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=900))
    context.bot.edit_message_text = AsyncMock(return_value=SimpleNamespace(message_id=77))
    context.bot.edit_message_reply_markup = AsyncMock()
    return context


def _run(coro):
    return asyncio.run(coro)


def test_button_tap_edits_the_tapped_message():
    context = _context()
    _run(track_update(_tap(), context))
    result = _run(show(context, chat_id=111, text="next", reply_markup=INLINE))

    context.bot.edit_message_text.assert_awaited_once_with(
        chat_id=111, message_id=77, text="next", reply_markup=INLINE
    )
    context.bot.send_message.assert_not_awaited()
    assert result.message_id == 77


def test_second_show_in_the_same_handler_is_sent_new():
    context = _context()
    _run(track_update(_tap(), context))
    _run(show(context, chat_id=111, text="first", reply_markup=INLINE))
    _run(show(context, chat_id=111, text="second", reply_markup=INLINE))

    assert context.bot.edit_message_text.await_count == 1
    context.bot.send_message.assert_awaited_once()
    # The message just edited keeps its buttons: only older prompts are stripped.
    context.bot.edit_message_reply_markup.assert_not_awaited()


@pytest.mark.parametrize("error", [BadRequest("Message can't be edited"), BadRequest("message to edit not found"), TelegramError("boom")])
def test_edit_failure_falls_back_to_a_new_message(error):
    context = _context()
    context.bot.edit_message_text.side_effect = error
    _run(track_update(_tap(), context))
    result = _run(show(context, chat_id=111, text="next", reply_markup=INLINE))

    context.bot.send_message.assert_awaited_once_with(chat_id=111, text="next", reply_markup=INLINE)
    assert result.message_id == 900


def test_message_not_modified_is_success_without_a_duplicate():
    context = _context()
    context.bot.edit_message_text.side_effect = BadRequest(
        "Message is not modified: specified new message content and reply markup are exactly the same"
    )
    _run(track_update(_tap(), context))
    _run(show(context, chat_id=111, text="same", reply_markup=INLINE))

    context.bot.send_message.assert_not_awaited()


@pytest.mark.parametrize(
    "markup",
    [
        ReplyKeyboardMarkup([["a"]]),
        ReplyKeyboardRemove(),
        ForceReply(),
    ],
)
def test_reply_keyboards_are_always_sent_new(markup):
    context = _context()
    _run(track_update(_tap(), context))
    _run(show(context, chat_id=111, text="share", reply_markup=markup))

    context.bot.edit_message_text.assert_not_awaited()
    context.bot.send_message.assert_awaited_once_with(chat_id=111, text="share", reply_markup=markup)


def test_other_chat_and_non_bot_or_caption_messages_are_never_edited():
    for update, chat_id in (
        (_tap(chat_id=111), 222),
        (_tap(from_user=HUMAN), 111),
        (_tap(text=None), 111),  # a photo with a caption has no .text
    ):
        context = _context()
        _run(track_update(update, context))
        _run(show(context, chat_id=chat_id, text="next", reply_markup=INLINE))
        context.bot.edit_message_text.assert_not_awaited()
        context.bot.send_message.assert_awaited_once()


def test_typed_answer_sends_new_and_strips_the_previous_prompt_buttons():
    context = _context()
    _run(track_update(_tap(), context))
    _run(show(context, chat_id=111, text="Type the area", reply_markup=INLINE))
    assert context.chat_data[LAST_PROMPT] == (111, 77)

    _run(track_update(_typed(), context))
    _run(show(context, chat_id=111, text="Which crop?", reply_markup=INLINE))

    context.bot.edit_message_reply_markup.assert_awaited_once_with(chat_id=111, message_id=77, reply_markup=None)
    context.bot.send_message.assert_awaited_once_with(chat_id=111, text="Which crop?", reply_markup=INLINE)
    assert context.chat_data[LAST_PROMPT] == (111, 900)


def test_failure_to_strip_the_old_keyboard_never_breaks_the_flow():
    context = _context()
    context.chat_data[LAST_PROMPT] = (111, 5)
    context.bot.edit_message_reply_markup.side_effect = BadRequest("message to edit not found")
    _run(track_update(_typed(), context))
    _run(show(context, chat_id=111, text="next", reply_markup=INLINE))
    context.bot.send_message.assert_awaited_once()


# --- through the real application with an in-memory Telegram ----------------


@pytest.fixture
def english_farmer(farmer):
    farmer.telegram_chat_id = 111
    farmer.preferred_language = Farmer.Language.ENGLISH
    farmer.save(update_fields=["telegram_chat_id", "preferred_language"])
    return farmer


def _texts(fake, start=0):
    return [m["text"] for m in fake.screens(111)[start:]]


@pytest.mark.django_db(transaction=True)
def test_e2e_tap_edits_in_place_and_typing_sends_new(english_farmer, machine_type):
    Machine.objects.create(name="Seed drill 1", machine_type=machine_type)
    fake = FakeTelegramRequest()
    updates = _UpdateFactory()

    async def scenario(feed):
        menu_tap = updates.callback(111, "menu:book", language_code="en")
        tapped_id = menu_tap["callback_query"]["message"]["message_id"]
        await feed(menu_tap)
        await feed(updates.callback(111, f"book:mt:{machine_type.pk}", language_code="en"))
        await feed(updates.callback(111, f"book:vil:{english_farmer.village_id}", language_code="en"))
        await feed(updates.callback(111, "book:unit:ACRE", language_code="en"))

        # Four taps: four edits, nothing new yet. Each edit targets the message that was tapped.
        assert len(fake.edited_messages(111)) == 4
        assert fake.sent_messages(111) == []
        assert fake.edited_messages(111)[0]["message_id"] == tapped_id
        assert "Type the field area" in fake.edited_messages(111)[-1]["text"]

        # Typing the area cannot edit anything: a new prompt appears and the old buttons go away.
        await feed(updates.text(111, "2.5", language_code="en"))
        assert len(fake.sent_messages(111)) == 1
        assert "Which crop" in fake.sent_messages(111)[0]["text"]
        stripped = [p for m, p in fake.calls if m == "editMessageReplyMarkup"]
        assert len(stripped) == 1 and not stripped[0].get("reply_markup")

    async_to_sync(_drive_app)(fake, scenario)


@pytest.mark.django_db(transaction=True)
def test_e2e_back_walks_each_booking_step_and_restores_the_draft(english_farmer, machine_type):
    Machine.objects.create(name="Seed drill 1", machine_type=machine_type)
    fake = FakeTelegramRequest()
    updates = _UpdateFactory()

    async def tap(feed, data):
        await feed(updates.callback(111, data, language_code="en"))
        return fake.screens(111)[-1]

    async def scenario(feed):
        await tap(feed, "menu:book")
        await tap(feed, f"book:mt:{machine_type.pk}")
        await tap(feed, f"book:vil:{english_farmer.village_id}")
        await tap(feed, "book:unit:ACRE")
        await feed(updates.text(111, "2.5", language_code="en"))
        await tap(feed, "book:crop:skip")
        summary = await tap(feed, "book:when:tomorrow")
        assert "Please confirm your booking" in summary["text"]
        assert "book:back" in _inline_callbacks(summary)

        # Summary -> when -> crop -> area value -> unit -> village -> machine -> menu.
        assert "When do you need" in (await tap(feed, "book:back"))["text"]
        assert "Which crop" in (await tap(feed, "book:back"))["text"]
        assert "Type the field area" in (await tap(feed, "book:back"))["text"]
        assert "Choose the area unit" in (await tap(feed, "book:back"))["text"]
        assert "Which village" in (await tap(feed, "book:back"))["text"]
        assert "Which equipment" in (await tap(feed, "book:back"))["text"]
        menu = await tap(feed, "book:back")
        assert "What would you like to do?" in menu["text"]
        assert "menu:book" in _inline_callbacks(menu)

        # The conversation ended cleanly: a fresh booking starts from the first step.
        assert "Which equipment" in (await tap(feed, "menu:book"))["text"]

    async_to_sync(_drive_app)(fake, scenario)


@pytest.mark.django_db(transaction=True)
def test_e2e_changing_a_step_after_back_updates_the_summary(english_farmer, machine_type):
    Machine.objects.create(name="Seed drill 1", machine_type=machine_type)
    fake = FakeTelegramRequest()
    updates = _UpdateFactory()

    async def tap(feed, data):
        await feed(updates.callback(111, data, language_code="en"))
        return fake.screens(111)[-1]

    async def scenario(feed):
        for data in ("menu:book", f"book:mt:{machine_type.pk}", f"book:vil:{english_farmer.village_id}", "book:unit:ACRE"):
            await tap(feed, data)
        await feed(updates.text(111, "2.5", language_code="en"))
        await tap(feed, "book:crop:skip")
        await tap(feed, "book:when:tomorrow")
        await tap(feed, "book:back")  # when
        await tap(feed, "book:back")  # crop
        assert "Type the field area" in (await tap(feed, "book:back"))["text"]
        await feed(updates.text(111, "4", language_code="en"))
        await tap(feed, "book:crop:skip")
        summary = await tap(feed, "book:when:today")
        assert "Area: 4 Acre" in summary["text"]

        # Change -> Area -> Back discards the edit and returns to the unchanged summary.
        await tap(feed, "book:change")
        assert "Choose the area unit" in (await tap(feed, "book:edit:area"))["text"]
        restored = await tap(feed, "book:back")
        assert "Area: 4 Acre" in restored["text"] and "Please confirm" in restored["text"]

    async_to_sync(_drive_app)(fake, scenario)


@pytest.mark.django_db(transaction=True)
def test_e2e_back_from_custom_date_and_district_list(english_farmer, machine_type):
    Machine.objects.create(name="Seed drill 1", machine_type=machine_type)
    fake = FakeTelegramRequest()
    updates = _UpdateFactory()

    async def tap(feed, data):
        await feed(updates.callback(111, data, language_code="en"))
        return fake.screens(111)[-1]

    async def scenario(feed):
        await tap(feed, "menu:book")
        await tap(feed, f"book:mt:{machine_type.pk}")
        assert "Choose a district" in (await tap(feed, "book:districts"))["text"]
        assert "Which village" in (await tap(feed, "book:back"))["text"]
        await tap(feed, f"book:vil:{english_farmer.village_id}")
        await tap(feed, "book:unit:ACRE")
        await feed(updates.text(111, "2", language_code="en"))
        await tap(feed, "book:crop:skip")
        assert "Type a date" in " ".join(
            b["text"] for row in fake.screens(111)[-1]["reply_markup"]["inline_keyboard"] for b in row
        )
        assert "DD-MM" in (await tap(feed, "book:when:custom"))["text"]
        assert "When do you need" in (await tap(feed, "book:back"))["text"]

    async_to_sync(_drive_app)(fake, scenario)


@pytest.mark.django_db(transaction=True)
def test_e2e_bills_bookings_language_and_help_have_a_back_to_the_menu(english_farmer):
    fake = FakeTelegramRequest()
    updates = _UpdateFactory()

    async def scenario(feed):
        for data in ("menu:bills", "menu:bookings", "menu:language", "menu:help"):
            await feed(updates.callback(111, data, language_code="en"))
            screen = fake.screens(111)[-1]
            assert "menu:home" in _inline_callbacks(screen), data
            await feed(updates.callback(111, "menu:home", language_code="en"))
            assert "What would you like to do?" in fake.screens(111)[-1]["text"]
        # Every one of those was an edit of the tapped message, never a new message.
        assert fake.sent_messages(111) == []

    async_to_sync(_drive_app)(fake, scenario)


@pytest.mark.django_db(transaction=True)
def test_e2e_cancel_ends_with_the_menu_on_the_same_message(english_farmer, machine_type):
    Machine.objects.create(name="Seed drill 1", machine_type=machine_type)
    fake = FakeTelegramRequest()
    updates = _UpdateFactory()

    async def scenario(feed):
        await feed(updates.callback(111, "menu:book", language_code="en"))
        await feed(updates.callback(111, "book:cancel", language_code="en"))
        last = fake.screens(111)[-1]
        assert last["text"] == "Booking cancelled."
        assert "menu:book" in _inline_callbacks(last)

    async_to_sync(_drive_app)(fake, scenario)
