"""Farmer tool requests: rules, availability, cancellation, staff hand-over and the messages sent."""

from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from billing.models import ToolDepositRefund
from core.models import Farmer
from notifications.models import NotificationLog
from operations.models import Tool, ToolCheckout, ToolRequest
from operations import tool_requests as svc
from operations.tool_services import checkout_tool, record_deposit_refund, return_tool


def today():
    return timezone.localdate()


@pytest.fixture
def sprayers(db):
    a = Tool.objects.create(name="Battery sprayer A", kind=Tool.Kind.SPRAYER, daily_rate=Decimal("300"), deposit=Decimal("1000"))
    b = Tool.objects.create(name="Battery sprayer B", kind=Tool.Kind.SPRAYER, daily_rate=Decimal("300"), deposit=Decimal("1000"))
    return a, b


@pytest.fixture
def farmer2(village):
    return Farmer.objects.create(name="Ravi Kumar", phone="9000000002", village=village, preferred_language="en")


@pytest.fixture
def sent(settings, monkeypatch):
    """Telegram configured; every sendMessage is recorded (chat_id, text)."""
    settings.NOTIFY_CHANNEL = "telegram"
    settings.TELEGRAM_BOT_TOKEN = "test:telegram-token"
    messages = []

    def handle(transport, request):
        if request.url.path.endswith("/sendMessage"):
            import json

            body = json.loads(request.read())
            messages.append((body["chat_id"], body["text"]))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle)
    return SimpleNamespace(messages=messages)


@pytest.fixture
def linked(farmer, sent):
    farmer.telegram_chat_id = 111
    farmer.preferred_language = Farmer.Language.ENGLISH
    farmer.save(update_fields=["telegram_chat_id", "preferred_language"])
    return farmer


def _in_commit(django_capture_on_commit_callbacks):
    return django_capture_on_commit_callbacks(execute=True)


# --- availability and rules -------------------------------------------------------------

def test_kinds_show_rate_deposit_and_free_count(sprayers):
    a, b = sprayers
    b.daily_rate = Decimal("250")  # the most common rate (300) wins
    b.save()
    offers = svc.kinds_for_farmers()
    assert [(o.kind, o.daily_rate, o.deposit, o.total, o.free_now) for o in offers] == [
        ("SPRAYER", Decimal("300"), Decimal("1000"), 2, 2),
    ]


def test_free_count_drops_for_checked_out_and_today_requests(sprayers, farmer2, farmer):
    a, b = sprayers
    checkout_tool(tool=a, farmer=farmer2, due_back=today() + timedelta(days=1))
    assert svc.kinds_for_farmers()[0].free_now == 1
    svc.request_tool(farmer, "SPRAYER", today(), 1)
    assert svc.kinds_for_farmers()[0].free_now == 0


def test_future_request_does_not_reduce_free_count_today(sprayers, farmer):
    svc.request_tool(farmer, "SPRAYER", today() + timedelta(days=2), 1)
    assert svc.kinds_for_farmers()[0].free_now == 2


def test_kinds_without_tools_are_left_out(sprayers):
    assert {o.kind for o in svc.kinds_for_farmers()} == {"SPRAYER"}


@pytest.mark.parametrize("start", [today() - timedelta(days=1), today() + timedelta(days=8)])
def test_start_date_must_be_within_a_week_from_today(sprayers, farmer, start):
    with pytest.raises(ValidationError, match="start date"):
        svc.request_tool(farmer, "SPRAYER", start, 1)


@pytest.mark.parametrize("days", [0, 15])
def test_days_must_be_1_to_14(sprayers, farmer, days):
    with pytest.raises(ValidationError, match="1 and 14"):
        svc.request_tool(farmer, "SPRAYER", today(), days)


def test_unknown_or_untooled_kind_is_refused(sprayers, farmer):
    with pytest.raises(ValidationError):
        svc.request_tool(farmer, "PUMP", today(), 1)
    with pytest.raises(ValidationError):
        svc.request_tool(farmer, "NOPE", today(), 1)


def test_one_open_request_per_kind(sprayers, farmer):
    first = svc.request_tool(farmer, "SPRAYER", today(), 2)
    assert first.status == ToolRequest.Status.REQUESTED
    with pytest.raises(ValidationError, match="open request"):
        svc.request_tool(farmer, "SPRAYER", today() + timedelta(days=3), 1)


def test_database_also_refuses_a_second_open_request(sprayers, farmer):
    ToolRequest.objects.create(farmer=farmer, kind="SPRAYER", start_date=today(), days=1)
    with pytest.raises(IntegrityError), transaction.atomic():
        ToolRequest.objects.create(farmer=farmer, kind="SPRAYER", start_date=today(), days=1)


def test_cancelled_request_frees_the_kind_again(sprayers, farmer):
    first = svc.request_tool(farmer, "SPRAYER", today(), 1)
    svc.cancel_request(farmer, first.pk)
    second = svc.request_tool(farmer, "SPRAYER", today(), 1)
    assert second.pk != first.pk


def test_request_end_date_is_last_rental_day(sprayers, farmer):
    request = svc.request_tool(farmer, "SPRAYER", today(), 3)
    assert request.due_back == today() + timedelta(days=2)


def test_other_farmers_may_request_the_same_kind(sprayers, farmer, farmer2):
    svc.request_tool(farmer, "SPRAYER", today(), 1)
    svc.request_tool(farmer2, "SPRAYER", today(), 1)
    assert ToolRequest.objects.filter(status=ToolRequest.Status.REQUESTED).count() == 2


# --- cancellation -----------------------------------------------------------------------

def test_farmer_cancels_only_their_own_open_request(sprayers, farmer, farmer2):
    mine = svc.request_tool(farmer, "SPRAYER", today(), 1)
    with pytest.raises(ValidationError):
        svc.cancel_request(farmer2, mine.pk)
    svc.cancel_request(farmer, mine.pk)
    mine.refresh_from_db()
    assert mine.status == ToolRequest.Status.CANCELLED
    with pytest.raises(ValidationError):
        svc.cancel_request(farmer, mine.pk)


def test_staff_cancel_tells_the_farmer_once(linked, sprayers, django_capture_on_commit_callbacks, sent):
    request = svc.request_tool(linked, "SPRAYER", today(), 1)
    with _in_commit(django_capture_on_commit_callbacks):
        svc.staff_cancel_request(request.pk)
    cancelled = [text for chat, text in sent.messages if f"TR-{request.pk}" in text and "cancelled" in text]
    assert len(cancelled) == 1
    with pytest.raises(ValidationError):
        svc.staff_cancel_request(request.pk)


# --- messages ---------------------------------------------------------------------------

def test_request_received_message_is_sent_once(linked, sprayers, django_capture_on_commit_callbacks, sent):
    with _in_commit(django_capture_on_commit_callbacks):
        request = svc.request_tool(linked, "SPRAYER", today(), 2)
    texts = [text for chat, text in sent.messages if chat == 111]
    assert len(texts) == 1
    assert f"TR-{request.pk}" in texts[0] and "₹1000 deposit" in texts[0]
    assert NotificationLog.objects.filter(template_key=f"tool_request:{request.pk}:received").count() == 1


def test_no_message_before_the_transaction_commits(linked, sprayers, sent):
    # Inside the test transaction nothing is committed, so the farmer message is not sent yet.
    svc.request_tool(linked, "SPRAYER", today(), 1)
    assert sent.messages == []


# --- staff hand-over --------------------------------------------------------------------

def test_check_out_links_request_and_sends_handover_once(linked, sprayers, django_capture_on_commit_callbacks, sent):
    request = svc.request_tool(linked, "SPRAYER", today(), 2)
    tool, _ = sprayers
    with _in_commit(django_capture_on_commit_callbacks):
        checkout = svc.check_out_request(request.pk, tool=tool, farmer=linked, due_back=request.due_back)
    request.refresh_from_db()
    assert request.status == ToolRequest.Status.CHECKED_OUT
    assert request.checkout == checkout
    assert checkout.request == request
    handovers = [text for chat, text in sent.messages if "handed over" in text]
    assert len(handovers) == 1
    assert "Battery sprayer A" in handovers[0] and "₹1000" in handovers[0]
    assert NotificationLog.objects.filter(template_key=f"tool_checkout:{checkout.pk}:handed_over").count() == 1


def test_check_out_refuses_closed_wrong_kind_or_wrong_farmer(linked, farmer2, sprayers, django_capture_on_commit_callbacks):
    tool, _ = sprayers
    request = svc.request_tool(linked, "SPRAYER", today(), 1)
    with pytest.raises(ValidationError, match="does not match"):
        svc.check_out_request(request.pk, tool=tool, farmer=farmer2, due_back=today())
    pump = Tool.objects.create(name="Pump 1", kind=Tool.Kind.PUMP)
    with pytest.raises(ValidationError, match="kind"):
        svc.check_out_request(request.pk, tool=pump, farmer=linked, due_back=today())
    svc.cancel_request(linked, request.pk)
    with pytest.raises(ValidationError, match="no longer open"):
        svc.check_out_request(request.pk, tool=tool, farmer=linked, due_back=today())


def test_failed_checkout_leaves_request_open(linked, sprayers):
    request = svc.request_tool(linked, "SPRAYER", today(), 1)
    tool, _ = sprayers
    with pytest.raises(ValidationError):
        svc.check_out_request(request.pk, tool=tool, farmer=linked, due_back=today() - timedelta(days=1))
    request.refresh_from_db()
    assert request.status == ToolRequest.Status.REQUESTED
    assert request.checkout is None


def test_refund_message_is_sent_once_per_refund(linked, sprayers, django_capture_on_commit_callbacks, sent):
    tool, _ = sprayers
    checkout = checkout_tool(tool=tool, farmer=linked, due_back=today())
    checkout.returned_at = timezone.now()
    checkout.save(update_fields=["returned_at"])
    with _in_commit(django_capture_on_commit_callbacks):
        refund = record_deposit_refund(checkout=checkout, amount=Decimal("600"), method=ToolDepositRefund.Method.UPI)
    refunds = [text for chat, text in sent.messages if "refunded" in text]
    assert len(refunds) == 1
    assert NotificationLog.objects.filter(template_key=f"tool_refund:{refund.pk}").count() == 1


# --- farmer's view ----------------------------------------------------------------------

def test_farmer_tools_shows_requests_and_late_fee_so_far(linked, sprayers, farmer2):
    tool, _ = sprayers
    request = svc.request_tool(linked, "SPRAYER", today(), 1)
    checkout = checkout_tool(tool=tool, farmer=linked, due_back=today())
    ToolCheckout.objects.filter(pk=checkout.pk).update(due_back=today() - timedelta(days=2))
    data = svc.farmer_tools(linked)
    assert [r.pk for r in data["requests"]] == [request.pk]
    (item,) = data["checkouts"]
    assert item["checkout"] == checkout
    assert item["days_late"] == 2
    assert item["late_fee"] == Decimal("600.00")


def test_farmer_tools_ignores_other_farmers(linked, farmer2, sprayers):
    tool, _ = sprayers
    checkout_tool(tool=tool, farmer=farmer2, due_back=today())
    data = svc.farmer_tools(linked)
    assert data == {"requests": [], "checkouts": []}


def test_open_requests_are_oldest_first(sprayers, farmer, farmer2):
    first = svc.request_tool(farmer, "SPRAYER", today(), 1)
    second = svc.request_tool(farmer2, "SPRAYER", today(), 1)
    assert [r.pk for r in svc.open_requests()] == [first.pk, second.pk]


# --- staff pages ------------------------------------------------------------------------

@pytest.fixture
def staff_client(client, django_user_model, db):
    admin, _ = Group.objects.get_or_create(name="Admin")
    user = django_user_model.objects.create_user(username="office")
    user.groups.add(admin)
    client.force_login(user)
    return client


@pytest.fixture
def operator_client(client, django_user_model, db):
    group, _ = Group.objects.get_or_create(name="Operator")
    user = django_user_model.objects.create_user(username="op")
    user.groups.add(group)
    client.force_login(user)
    return client


def test_tools_page_lists_requests_and_check_out_prefills(staff_client, linked, sprayers):
    from django.urls import reverse

    request = svc.request_tool(linked, "SPRAYER", today(), 3)
    page = staff_client.get(reverse("tools:list"))
    assert page.status_code == 200
    assert f"TR-{request.pk}" in page.content.decode()
    assert "Requests from farmers (1)" in page.content.decode()

    form = staff_client.get(reverse("tools:checkout") + f"?request={request.pk}")
    body = form.content.decode()
    assert form.status_code == 200
    assert f'value="{request.pk}"' in body
    assert f'value="{linked.pk}" selected' in body


def test_staff_post_hands_over_through_the_request(staff_client, linked, sprayers, django_capture_on_commit_callbacks, sent):
    from django.urls import reverse

    tool, _ = sprayers
    request = svc.request_tool(linked, "SPRAYER", today(), 2)
    with _in_commit(django_capture_on_commit_callbacks):
        response = staff_client.post(reverse("tools:checkout") + f"?request={request.pk}", {
            "tool": tool.pk, "farmer": linked.pk, "due_back": request.due_back.isoformat(),
            "condition_out": "", "tool_request": request.pk,
        })
    assert response.status_code == 302
    request.refresh_from_db()
    assert request.status == ToolRequest.Status.CHECKED_OUT
    assert ToolCheckout.objects.filter(tool=tool, farmer=linked, returned_at__isnull=True).count() == 1
    assert len([t for _, t in sent.messages if "handed over" in t]) == 1


def test_staff_cancel_button_cancels_and_notifies(staff_client, linked, sprayers, django_capture_on_commit_callbacks, sent):
    from django.urls import reverse

    request = svc.request_tool(linked, "SPRAYER", today(), 1)
    with _in_commit(django_capture_on_commit_callbacks):
        response = staff_client.post(reverse("tools:request-cancel", args=[request.pk]))
    assert response.status_code == 302
    request.refresh_from_db()
    assert request.status == ToolRequest.Status.CANCELLED
    assert len([t for _, t in sent.messages if "cancelled" in t]) == 1


def test_operators_cannot_use_staff_request_actions(operator_client, linked, sprayers):
    from django.urls import reverse

    request = svc.request_tool(linked, "SPRAYER", today(), 1)
    assert operator_client.get(reverse("tools:list")).status_code == 403
    assert operator_client.post(reverse("tools:request-cancel", args=[request.pk])).status_code == 403
    request.refresh_from_db()
    assert request.status == ToolRequest.Status.REQUESTED
