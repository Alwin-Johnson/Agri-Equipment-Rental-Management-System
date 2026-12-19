import json
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from django.contrib.auth.models import Group
from django.core.exceptions import ImproperlyConfigured
from django.core.management import call_command
from django.db import OperationalError
from django.db.backends.postgresql.psycopg_any import DateTimeTZRange
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from billing.models import Bill, BillLine
from bookings.models import Assignment
from bookings.scheduling import day_window
from notifications.channels import ChannelNotConfigured, TelegramChannel, WhatsAppChannel
from notifications.messages import bill_reminder, booking_cancelled, booking_changed, booking_message, job_tomorrow
from notifications.models import NotificationLog
from notifications.service import notify, recently_notified
from test_schedule_board import standalone
from test_staff_pages import assignment_data, calendar, demo  # noqa: F401


@pytest.fixture
def office(client, django_user_model, db):
    admin, _ = Group.objects.get_or_create(name="Admin")
    Group.objects.get_or_create(name="Owner")
    user = django_user_model.objects.create_user(username="office")
    user.groups.add(admin)
    client.force_login(user)
    return client


@pytest.fixture(autouse=True)
def messaging(monkeypatch, settings):
    settings.NOTIFY_CHANNEL = "telegram"
    settings.TELEGRAM_BOT_TOKEN = "test:telegram-token"
    settings.WHATSAPP_TOKEN = "test-whatsapp-token"
    settings.WHATSAPP_PHONE_NUMBER_ID = "1234"
    settings.WHATSAPP_TEMPLATES = {}
    requests = []

    def send(transport, request):
        requests.append(request)
        return httpx.Response(200, json={"ok": True, "messages": [{"id": "wamid.test"}]})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
    return requests


def test_telegram(messaging, monkeypatch, caplog, settings):
    assert TelegramChannel().send(123, "नमस्ते")
    assert messaging[0].url.path == "/bottest:telegram-token/sendMessage"
    assert json.loads(messaging[0].content) == {"chat_id": 123, "text": "नमस्ते"}
    assert messaging[0].extensions["timeout"]["read"] == 10

    def fail(transport, request):
        raise httpx.ConnectError(f"Could not reach {request.url}", request=request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", fail)
    with pytest.raises(RuntimeError) as exc:
        TelegramChannel().send(123, "नमस्ते")
    assert settings.TELEGRAM_BOT_TOKEN not in str(exc.value)
    assert exc.value.__context__ is None
    assert settings.TELEGRAM_BOT_TOKEN not in caplog.text
    with override_settings(TELEGRAM_BOT_TOKEN=""):
        with pytest.raises(ChannelNotConfigured, match="Telegram bot token not set"):
            TelegramChannel().send(123, "नमस्ते")


def test_whatsapp(messaging, farmer, settings):
    assert WhatsAppChannel().send("+91 90000 00001", "नमस्ते")
    assert messaging[0].url.path == "/v21.0/1234/messages"
    assert messaging[0].headers["authorization"] == "Bearer test-whatsapp-token"
    assert json.loads(messaging[0].content) == {
        "messaging_product": "whatsapp", "to": "919000000001", "type": "text", "text": {"body": "नमस्ते"},
    }
    with override_settings(NOTIFY_CHANNEL="whatsapp", WHATSAPP_TEMPLATES={"bill_reminder": "payment_due"}):
        log = notify(farmer=farmer, template_key="bill_reminder:42", text="नमस्ते")
    assert log.channel == NotificationLog.Channel.WHATSAPP
    assert json.loads(messaging[-1].content) == {
        "messaging_product": "whatsapp", "to": "919000000001", "type": "template",
        "template": {
            "name": "payment_due", "language": {"code": "hi"},
            "components": [{"type": "body", "parameters": [{"type": "text", "text": "नमस्ते"}]}],
        },
    }
    for name in ("WHATSAPP_TOKEN", "WHATSAPP_PHONE_NUMBER_ID"):
        with override_settings(**{name: ""}):
            with pytest.raises(ChannelNotConfigured):
                WhatsAppChannel().send("9000000001", "नमस्ते")


@pytest.mark.parametrize("result", ["sent", "rejected", "exception", "unlinked", "unconfigured"])
def test_notify_creates_one_log(farmer, result, monkeypatch, settings, messaging):
    if result != "unlinked":
        farmer.telegram_chat_id = 123

    if result == "unconfigured":
        settings.TELEGRAM_BOT_TOKEN = ""
    elif result == "rejected":
        monkeypatch.setattr(TelegramChannel, "send", lambda *args: False)
    elif result == "exception":
        def fail(*args):
            raise RuntimeError("test:telegram-token was rejected")
        monkeypatch.setattr(TelegramChannel, "send", fail)

    log = notify(farmer=farmer, template_key="booking_confirmed:22", text="नमस्ते")
    expected = {"sent": "SENT", "rejected": "FAILED", "exception": "FAILED",
                "unlinked": "NO_CHANNEL", "unconfigured": "NO_CHANNEL"}
    assert NotificationLog.objects.get() == log
    assert log.status == expected[result]
    assert bool(log.sent_at) == (result == "sent")
    assert "test:telegram-token" not in log.error
    assert len(messaging) == (1 if result == "sent" else 0)
    assert recently_notified(farmer, log.template_key, timedelta(minutes=1))


def test_notify_telegram_reply_markup(farmer, messaging):
    farmer.telegram_chat_id = 123
    markup = {"inline_keyboard": [[{"text": "Confirm", "callback_data": "job:ok:1"}]]}

    notify(farmer=farmer, template_key="job_completed:1", text="नमस्ते", reply_markup=markup)
    with_markup = json.loads(messaging[0].content)
    assert with_markup == {"chat_id": 123, "text": "नमस्ते", "reply_markup": markup}

    notify(farmer=farmer, template_key="job_completed:2", text="नमस्ते")
    without_markup = json.loads(messaging[1].content)
    assert without_markup == {"chat_id": 123, "text": "नमस्ते"}
    assert "reply_markup" not in without_markup

    notify(
        farmer=farmer,
        template_key="job_completed:3",
        text="नमस्ते",
        channel="whatsapp",
        reply_markup=markup,
    )
    wa_payload = json.loads(messaging[2].content)
    assert "reply_markup" not in wa_payload


def test_notify_does_not_send_when_log_cannot_be_created(farmer, monkeypatch, messaging):
    farmer.telegram_chat_id = 123

    def fail(*args, **kwargs):
        raise OperationalError("Database unavailable")

    monkeypatch.setattr(NotificationLog, "save", fail)
    log = notify(farmer=farmer, template_key="booking_confirmed:22", text="नमस्ते")
    assert log.status == NotificationLog.Status.FAILED
    assert log.pk is None and not messaging


def test_invalid_notify_channel(monkeypatch):
    import runpy

    monkeypatch.setenv("NOTIFY_CHANNEL", "sms")
    with pytest.raises(ImproperlyConfigured, match="NOTIFY_CHANNEL"):
        runpy.run_path(str(Path("config/settings.py").resolve()))


def test_hindi_messages():
    start = datetime(2026, 12, 19, 3, 30, tzinfo=UTC)
    farmer = SimpleNamespace(name="Meera Patel")
    booking = SimpleNamespace(farmer=farmer, machine_type="Seed drill", village="Simrol")
    assignment = SimpleNamespace(
        booking=booking, slot=DateTimeTZRange(start, start + timedelta(hours=2)),
        machine="Tractor 1", operator="Ravi",
    )
    expected_suffix = " – धरती एग्री रेंटल्स"
    assert booking_changed(booking, assignment) == (
        "नमस्ते Meera Patel जी, आपकी बुकिंग का समय बदला है: Seed drill, 19/12/2026 को 09:00–11:00 बजे।"
        + expected_suffix
    )
    assert booking_cancelled(booking) == "नमस्ते Meera Patel जी, आपकी Seed drill की बुकिंग रद्द कर दी गई है।" + expected_suffix
    assert job_tomorrow(assignment) == (
        "नमस्ते Meera Patel जी, कल 09:00 बजे Tractor 1 आपके खेत (Simrol) पहुँचेगा। ऑपरेटर: Ravi।" + expected_suffix
    )
    bill = SimpleNamespace(farmer=farmer, number="KS-2026-00001", due_date=start.date())
    assert "UPI से भुगतान करें: dharti@upi।" in bill_reminder(bill, Decimal("10.00"), "dharti@upi")


@pytest.mark.usefixtures("rained_village")
def test_booking_messages_after_commit(office, calendar, django_capture_on_commit_callbacks):
    assignment, booking, machine, operator = calendar
    data = assignment_data(assignment, operator) | {"machine": machine.pk}
    assign_url = reverse("bookings:assign", args=[booking.pk])
    assert not NotificationLog.objects.exists()
    with django_capture_on_commit_callbacks(execute=True) as callbacks:
        assert office.post(assign_url, data).status_code == 302
        assert not NotificationLog.objects.exists()
    assert len(callbacks) == 1
    initial = booking.assignments.get()
    assert NotificationLog.objects.get().template_key == f"booking_confirmed:{initial.pk}"
    assert NotificationLog.objects.get().text == booking_message(booking, initial)
    with django_capture_on_commit_callbacks(execute=True) as callbacks:
        assert office.post(reverse("bookings:replan", args=[booking.pk])).status_code == 302
    assert callbacks == []
    with django_capture_on_commit_callbacks(execute=True) as callbacks:
        assert office.post(assign_url, data).status_code == 302
        assert NotificationLog.objects.count() == 1
    assert len(callbacks) == 1
    assert NotificationLog.objects.first().template_key == f"booking_changed:{booking.assignments.get(is_active=True).pk}"
    with django_capture_on_commit_callbacks(execute=True) as callbacks:
        assert office.post(reverse("bookings:cancel", args=[booking.pk])).status_code == 302
        assert NotificationLog.objects.count() == 2
    assert len(callbacks) == 1
    log = NotificationLog.objects.first()
    assert log.template_key == f"booking_cancelled:{booking.pk}"
    assert b"Send on WhatsApp instead" in office.get(reverse("bookings:detail", args=[booking.pk])).content
    handoff = reverse("core:message-whatsapp", args=[booking.farmer_id, log.pk])
    assert office.get(handoff).status_code == 405
    assert office.post(handoff).url.startswith("https://wa.me/")
    assert NotificationLog.objects.first().channel == NotificationLog.Channel.WHATSAPP


def make_bill(farmer, days):
    today = timezone.localdate()
    bill = Bill.objects.create(farmer=farmer, issued_on=today - timedelta(days=10),
                               due_date=today + timedelta(days=days), status=Bill.Status.ISSUED)
    BillLine.objects.create(bill=bill, description="Machine hire", quantity=1, unit=BillLine.Unit.FLAT, rate=400)
    return bill


@pytest.mark.django_db(transaction=True)
def test_due_reminders(office, calendar, farmer, messaging):
    farmer.telegram_chat_id = 123
    farmer.save(update_fields=["telegram_chat_id"])
    overdue, soon, recent, _, older = [make_bill(farmer, days) for days in (-1, 2, 0, 3, -4)]
    for bill in (recent, older):
        log = NotificationLog.objects.create(
            farmer=farmer, channel="TELEGRAM", template_key=f"bill_reminder:{bill.pk}", status="SENT",
        )
        if bill == older:
            NotificationLog.objects.filter(pk=log.pk).update(created_at=timezone.now() - timedelta(days=4))
    assignment, booking, machine, operator = calendar
    start, _ = day_window(timezone.localdate() + timedelta(days=1), working=False)
    assignment.slot = DateTimeTZRange(start, start + timedelta(hours=1))
    assignment.save(update_fields=["slot"])
    already_reminded = Assignment.objects.create(
        booking=booking, machine=machine, operator=operator, slot=assignment.slot,
    )
    NotificationLog.objects.create(
        farmer=farmer, channel="TELEGRAM", template_key=f"job_tomorrow:{already_reminded.pk}", status="NO_CHANNEL",
    )
    output = StringIO()
    call_command("send_due_reminders", dry_run=True, stdout=output)
    assert set(output.getvalue().splitlines()) == {
        f"Would send bill_reminder:{overdue.pk}", f"Would send bill_reminder:{soon.pk}",
        f"Would send bill_reminder:{older.pk}", f"Would send job_tomorrow:{assignment.pk}",
        "Would send 4 reminders.",
    }
    assert NotificationLog.objects.count() == 3 and not messaging
    assert b"Send due reminders now (4)" in office.get(reverse("billing:list")).content
    output = StringIO()
    call_command("send_due_reminders", stdout=output)
    assert output.getvalue().endswith("Sent 4, not reachable 0, failed 0\n")
    assert NotificationLog.objects.count() == 7 and len(messaging) == 4
    due_url = reverse("billing:remind-due")
    assert office.get(due_url).status_code == 405
    response = office.post(due_url)
    assert b"Sent 0, not reachable 0, failed 0" in office.get(response.url).content
    assert NotificationLog.objects.count() == 7


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("age", "label"),
    [
        (timedelta(seconds=59), "just now"),
        (timedelta(minutes=5), "5 minutes ago"),
        (timedelta(hours=2), "2 hours ago"),
        (timedelta(days=1), "yesterday"),
        (timedelta(days=3), "16 Dec 2026"),
    ],
)
def test_bill_last_reminder_uses_successful_contact_time(office, farmer, monkeypatch, age, label):
    now = datetime(2026, 12, 19, 10, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)
    bill = make_bill(farmer, 2)
    detail = reverse("billing:detail", args=[bill.pk])
    key = f"bill_reminder:{bill.pk}"
    NotificationLog.objects.create(farmer=farmer, channel="TELEGRAM", template_key=key, status="NO_CHANNEL")
    assert b"No reminder sent yet" in office.get(detail).content

    NotificationLog.objects.create(
        farmer=farmer, channel="WHATSAPP", template_key=key, status="SENT", sent_at=now - age,
    )
    NotificationLog.objects.create(
        farmer=farmer, channel="TELEGRAM", template_key=key, status="FAILED", sent_at=now,
    )
    content = office.get(detail).content.decode()
    assert f"Last reminder: previously sent via WhatsApp {label}" in content
    assert "Send on WhatsApp instead" in content


@pytest.mark.previews
@pytest.mark.django_db(transaction=True)
def test_reminder_pages(office, demo):
    bill = Bill.objects.get(farmer__name="Ramesh Patel")
    farmer = bill.farmer
    farmer.telegram_chat_id = 123
    farmer.save(update_fields=["telegram_chat_id"])
    detail = reverse("billing:detail", args=[bill.pk])
    remind = reverse("billing:remind", args=[bill.pk])
    assert office.get(remind).status_code == 405
    initial = office.get(detail)
    assert b"No reminder sent yet" in initial.content
    assert b'<button class="btn btn--secondary" type="submit">Send reminder</button>' in initial.content
    money = office.get(reverse("billing:list"))
    assert office.post(remind).url == detail
    sent = office.get(detail)
    assert b"Reminder sent on Telegram to Ramesh Patel." in sent.content
    assert b"Last reminder: sent on Telegram just now" in sent.content
    assert b"Send on WhatsApp instead" not in sent.content

    farmer.telegram_chat_id = None
    farmer.save(update_fields=["telegram_chat_id"])
    assert office.post(remind).url == detail
    fallback = office.get(detail)
    assert b"hasn&#x27;t linked Telegram" in fallback.content
    assert b"Last reminder: previously sent via Telegram just now" in fallback.content
    assert b"sent on Telegram" not in fallback.content
    actions, summary = fallback.content.split(b'<div class="reminder-actions">', 1)[1].split(b"</div>", 1)
    for label in (b"Send reminder", b"Send on WhatsApp instead"):
        assert b'<button class="btn btn--secondary" type="submit">' + label + b"</button>" in actions
    assert summary.lstrip().startswith(b'<p class="reminder-meta">Last reminder:')
    NotificationLog.objects.create(
        farmer=farmer, channel=NotificationLog.Channel.TELEGRAM, template_key="booking_confirmed:1",
        status=NotificationLog.Status.SENT, sent_at=timezone.now(),
    )
    failed = NotificationLog.objects.create(
        farmer=farmer, channel=NotificationLog.Channel.TELEGRAM, template_key="job_tomorrow:1",
        status=NotificationLog.Status.FAILED,
    )
    action = reverse("core:message-whatsapp", args=[farmer.pk, failed.pk])
    assert office.post(action).url.startswith("https://wa.me/")
    history = office.get(reverse("core:farmer-detail", args=[farmer.pk]))
    content = history.content.decode()
    assert re.search(
        r"<strong>Job tomorrow</strong>\s*<time [^>]+>[^<]+</time>\s*"
        r'<span class="reminder-meta">Telegram</span>\s*'
        r'<span class="status status--brick">Failed</span>\s*</div>\s*'
        rf'<form class="message-fallback" method="post" action="{re.escape(action)}">',
        content,
    )
    assert content.count("Send on WhatsApp instead") == 1
    for tone, label in (("haldi", "Not reachable"), ("leaf", "Sent"), ("leaf", "Opened in WhatsApp")):
        assert f'<span class="status status--{tone}">{label}</span>' in content

    target = Path(".preview/notify")
    target.mkdir(parents=True, exist_ok=True)
    for name, response in {
        "bill-reminder-sent": sent, "bill-reminder-fallback": fallback,
        "farmer-messages": history, "money-due-reminders": money,
    }.items():
        (target / f"{name}.html").write_text(standalone(response), encoding="utf-8")
