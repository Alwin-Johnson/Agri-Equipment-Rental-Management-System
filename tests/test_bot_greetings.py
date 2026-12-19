"""Typing a greeting does exactly what /start does."""

import pytest
from asgiref.sync import async_to_sync

from bookings.models import Booking
from bot.handlers.start import CONTACT_REQUEST_EN, CONTACT_REQUEST_HI, GREETING_PATTERN, MENU_PROMPT_EN
from core.models import Farmer, Machine
from tests.test_bot_e2e import FakeTelegramRequest, _drive_app, _inline_callbacks, _UpdateFactory


@pytest.mark.parametrize(
    "text",
    [
        "hi", "Hi", "HI", "hii", "hiii", "hello", "Hello!", "  hey  ", "helo", "heyy", "namaste", "Namaskar",
        "ram ram", "Ram  Ram", "hello!!! 🙏", "hi.", "नमस्ते", "नमस्ते!", "नमस्कार 🙏", "हाय", "हेलो", "राम राम",
    ],
)
def test_greetings_match(text):
    assert GREETING_PATTERN.match(text)


@pytest.mark.parametrize(
    "text",
    ["", "hi there", "hello I need a tractor", "history", "2.5", "wheat", "हाय राम कितना", "namaste ji bhai", "English"],
)
def test_other_text_is_not_a_greeting(text):
    assert not GREETING_PATTERN.match(text)


@pytest.mark.parametrize(("greeting", "expected"), [("hi", CONTACT_REQUEST_HI), ("नमस्ते", CONTACT_REQUEST_HI)])
@pytest.mark.django_db(transaction=True)
def test_greeting_from_unlinked_chat_starts_contact_linking_like_start(greeting, expected):
    results = {}
    for word in (greeting, "/start"):
        fake = FakeTelegramRequest()
        updates = _UpdateFactory()

        async def scenario(feed, fake=fake, updates=updates, word=word):
            await feed(updates.text(333, word))

        async_to_sync(_drive_app)(fake, scenario)
        results[word] = fake.sent_messages(333)
    assert results[greeting] == results["/start"]
    assert len(results[greeting]) == 1
    assert results[greeting][0]["text"] == expected
    assert results[greeting][0]["reply_markup"]["keyboard"][0][0]["request_contact"] is True


@pytest.mark.django_db(transaction=True)
def test_english_greeting_from_unlinked_english_user_asks_for_contact():
    fake = FakeTelegramRequest()
    updates = _UpdateFactory()

    async def scenario(feed):
        await feed(updates.text(333, "Hello", language_code="en"))

    async_to_sync(_drive_app)(fake, scenario)
    assert fake.sent_messages(333)[-1]["text"] == CONTACT_REQUEST_EN


@pytest.mark.django_db(transaction=True)
def test_greeting_from_linked_chat_shows_the_menu(farmer):
    farmer.telegram_chat_id = 111
    farmer.preferred_language = Farmer.Language.ENGLISH
    farmer.save(update_fields=["telegram_chat_id", "preferred_language"])
    fake = FakeTelegramRequest()
    updates = _UpdateFactory()

    async def scenario(feed):
        await feed(updates.text(111, "hi", language_code="en"))

    async_to_sync(_drive_app)(fake, scenario)
    menu = fake.sent_messages(111)[-1]
    assert menu["text"] == MENU_PROMPT_EN
    assert "menu:book" in _inline_callbacks(menu)


@pytest.mark.parametrize("step", ["area", "crop", "custom_date"])
@pytest.mark.django_db(transaction=True)
def test_greeting_mid_booking_behaves_like_start_and_is_not_saved_as_an_answer(farmer, machine_type, step):
    farmer.telegram_chat_id = 111
    farmer.preferred_language = Farmer.Language.ENGLISH
    farmer.save(update_fields=["telegram_chat_id", "preferred_language"])
    Machine.objects.create(name="Seed drill 1", machine_type=machine_type)

    outcomes = {}
    for word in ("hi", "/start"):
        fake = FakeTelegramRequest()
        updates = _UpdateFactory()

        async def scenario(feed, fake=fake, updates=updates, word=word):
            async def tap(data):
                await feed(updates.callback(111, data, language_code="en"))

            await tap("menu:book")
            await tap(f"book:mt:{machine_type.pk}")
            await tap(f"book:vil:{farmer.village_id}")
            await tap("book:unit:ACRE")
            if step != "area":
                await feed(updates.text(111, "2", language_code="en"))
            if step == "custom_date":
                await tap("book:crop:skip")
                await tap("book:when:custom")
            before = len(fake.calls)
            await feed(updates.text(111, word, language_code="en"))
            outcomes[word] = [(m, p.get("text")) for m, p in fake.calls[before:] if m == "sendMessage"]
            # The flow is over: the old step no longer reacts, and a new booking starts from scratch.
            await feed(updates.text(111, "wheat", language_code="en"))
            await tap("book:crop:skip")
            await tap("menu:book")
            assert "Which equipment" in fake.sent_messages(111)[-1]["text"]

        async_to_sync(_drive_app)(fake, scenario)
        assert not Booking.objects.exists()

    assert outcomes["hi"] == outcomes["/start"]
    assert outcomes["hi"][-1][1] == MENU_PROMPT_EN
    assert not any("valid" in (text or "") for _, text in outcomes["hi"])
