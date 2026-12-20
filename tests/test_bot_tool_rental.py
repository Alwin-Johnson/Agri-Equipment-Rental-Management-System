"""Farmer tool rental through the real bot Application with the fake Bot API."""

from datetime import timedelta

import pytest
from asgiref.sync import async_to_sync
from django.utils import timezone

from core.models import Farmer
from notifications.models import NotificationLog
from operations.models import Tool, ToolCheckout, ToolRequest
from operations.tool_services import checkout_tool
from test_bot_e2e import (  # noqa: F401  (shared fake Bot API and update builders)
    FakeTelegramRequest, _UpdateFactory, _drive_app, _inline_callbacks, _inline_labels,
)


@pytest.fixture
def linked_farmer(farmer):
    farmer.telegram_chat_id = 111
    farmer.preferred_language = Farmer.Language.ENGLISH
    farmer.save(update_fields=["telegram_chat_id", "preferred_language"])
    return farmer


@pytest.fixture
def sprayer(db):
    return Tool.objects.create(name="Battery sprayer A", kind=Tool.Kind.SPRAYER, daily_rate=300, deposit=1000)


def _run(fake, steps):
    async def scenario(feed):
        updates = _UpdateFactory()
        for data in steps:
            if data.startswith("text:"):
                await feed(updates.text(111, data[5:], language_code="en"))
            else:
                await feed(updates.callback(111, data, language_code="en"))

    async_to_sync(_drive_app)(fake, scenario)


@pytest.mark.django_db(transaction=True)
def test_farmer_rents_a_tool_end_to_end(linked_farmer, sprayer):
    fake = FakeTelegramRequest()
    _run(fake, ["menu:tools"])
    kind_screen = fake.screens(111)[-1]
    labels = _inline_labels(kind_screen)
    assert "Sprayer · ₹300/day · 1 free" in labels

    _run(fake, ["trent:kind:SPRAYER"])
    start_screen = fake.screens(111)[-1]
    assert "trent:when:SPRAYER:0" in _inline_callbacks(start_screen)
    assert "trent:when:SPRAYER:2" in _inline_callbacks(start_screen)

    _run(fake, ["trent:when:SPRAYER:1"])
    days_screen = fake.screens(111)[-1]
    assert {"trent:days:SPRAYER:1:1", "trent:days:SPRAYER:1:2", "trent:days:SPRAYER:1:3",
            "trent:days:SPRAYER:1:5", "trent:days:SPRAYER:1:7"} <= set(_inline_callbacks(days_screen))

    _run(fake, ["trent:days:SPRAYER:1:2"])
    confirm = fake.screens(111)[-1]
    assert "Estimated rent: ₹600" in confirm["text"]
    assert "₹1,000 deposit at the office" in confirm["text"]
    assert ToolRequest.objects.count() == 0  # nothing saved until Confirm

    _run(fake, ["trent:save:SPRAYER:1:2"])
    request = ToolRequest.objects.get()
    done = fake.screens(111)[-1]
    assert f"TR-{request.pk}" in done["text"]
    assert request.start_date == timezone.localdate() + timedelta(days=1)
    assert request.days == 2 and request.farmer == linked_farmer
    assert NotificationLog.objects.filter(template_key=f"tool_request:{request.pk}:received").count() == 1

    _run(fake, ["menu:mytools"])
    mine = fake.screens(111)[-1]
    assert f"• TR-{request.pk}: Sprayer" in mine["text"]
    assert f"trent:cx:{request.pk}" in _inline_callbacks(mine)

    _run(fake, [f"trent:cx:{request.pk}"])
    assert f"trent:cxy:{request.pk}" in _inline_callbacks(fake.screens(111)[-1])
    _run(fake, [f"trent:cxy:{request.pk}"])
    request.refresh_from_db()
    assert request.status == ToolRequest.Status.CANCELLED
    assert "has been cancelled" in fake.screens(111)[-1]["text"]


@pytest.mark.django_db(transaction=True)
def test_second_open_request_for_same_kind_is_refused_on_screen(linked_farmer, sprayer):
    ToolRequest.objects.create(farmer=linked_farmer, kind="SPRAYER", start_date=timezone.localdate(), days=1)
    fake = FakeTelegramRequest()
    _run(fake, ["trent:save:SPRAYER:0:1"])
    assert ToolRequest.objects.count() == 1
    assert "open request" in fake.screens(111)[-1]["text"]


@pytest.mark.django_db(transaction=True)
def test_my_tools_shows_tools_with_the_farmer_and_late_fee(linked_farmer, sprayer):
    checkout = checkout_tool(tool=sprayer, farmer=linked_farmer, due_back=timezone.localdate())
    # Move the due date into the past (checkout itself refuses a past due date).
    ToolCheckout.objects.filter(pk=checkout.pk).update(due_back=timezone.localdate() - timedelta(days=2))
    fake = FakeTelegramRequest()
    _run(fake, ["menu:mytools"])
    text = fake.screens(111)[-1]["text"]
    assert "Battery sprayer A: due back" in text
    assert "2 days late, late fee ₹600" in text


@pytest.mark.django_db(transaction=True)
def test_unlinked_chat_gets_onboarding_not_rental(farmer):
    fake = FakeTelegramRequest()
    _run(fake, ["menu:tools"])
    assert fake.screens(111)[-1]["reply_markup"]["keyboard"][0][0]["request_contact"] is True
    assert ToolRequest.objects.count() == 0


@pytest.mark.django_db(transaction=True)
def test_menu_offers_rent_and_my_tools_buttons(linked_farmer):
    fake = FakeTelegramRequest()

    async def scenario(feed):
        updates = _UpdateFactory()
        await feed(updates.text(111, "/start", language_code="en"))

    async_to_sync(_drive_app)(fake, scenario)
    callbacks = set(_inline_callbacks(fake.screens(111)[-1]))
    assert {"menu:tools", "menu:mytools"} <= callbacks


@pytest.mark.django_db(transaction=True)
def test_hindi_kind_labels_and_queue_wording_when_none_free(linked_farmer, sprayer):
    linked_farmer.preferred_language = Farmer.Language.HINDI
    linked_farmer.save(update_fields=["preferred_language"])
    ToolRequest.objects.create(farmer=linked_farmer, kind="SPRAYER", start_date=timezone.localdate(), days=1)
    fake = FakeTelegramRequest()
    _run(fake, ["menu:tools"])
    labels = _inline_labels(fake.screens(111)[-1])
    assert "स्प्रेयर · ₹300/दिन · अभी कोई खाली नहीं, बारी में जोड़ें" in labels
