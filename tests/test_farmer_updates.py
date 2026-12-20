from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest
from django.contrib.auth.models import Group
from django.urls import reverse
from django.utils import timezone

from billing import delivery
from billing.models import Bill, BillLine, Payment
from billing.pdf import bill_pdf
from billing.services import create_bill_for_job
from bookings.models import Assignment, Booking
from core.models import Machine, Operator
from django.db.backends.postgresql.psycopg_any import DateTimeTZRange
from notifications.models import NotificationLog
from operations.services import complete_job, start_job
from test_staff_pages import assignment_data, booking_data, calendar  # noqa: F401


REAL_ASYNC_DELIVERY = delivery.deliver_bill_async  # captured before the autouse guard replaces it


def test_async_delivery_starts_a_daemon_thread(monkeypatch):
    started = []

    class FakeThread:
        def __init__(self, target, args, daemon, name):
            started.append((target, args, daemon))

        def start(self):
            pass

    monkeypatch.setattr(delivery, "RUN_SYNC", False)
    monkeypatch.setattr(delivery.threading, "Thread", FakeThread)
    REAL_ASYNC_DELIVERY(42)
    assert started == [(delivery._thread_main, (42,), True)]


@pytest.fixture
def office(client, django_user_model, db):
    admin, _ = Group.objects.get_or_create(name="Admin")
    user = django_user_model.objects.create_user(username="office")
    user.groups.add(admin)
    client.force_login(user)
    return client


@pytest.fixture
def telegram(settings, monkeypatch):
    """Telegram configured; every Bot API call is recorded and answered with ok (or as the test sets)."""
    settings.NOTIFY_CHANNEL = "telegram"
    settings.TELEGRAM_BOT_TOKEN = "test:telegram-token"
    settings.UPI_VPA = "dharti@upi"
    calls = []
    outcome = {"send_document_ok": True}

    def send(transport, request):
        body = request.read()
        calls.append((request.url.path, body))
        if request.url.path.endswith("/sendDocument"):
            return httpx.Response(200, json={"ok": outcome["send_document_ok"]})
        return httpx.Response(200, json={"ok": True, "messages": [{"id": "wamid.test"}]})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
    return SimpleNamespace(calls=calls, outcome=outcome)


@pytest.fixture
def sync_bill_delivery(monkeypatch):
    """Run bill delivery inline when the transaction commits (the autouse guard turns it off)."""
    monkeypatch.setattr(delivery, "RUN_SYNC", True)
    monkeypatch.setattr(delivery, "deliver_bill_async", delivery._deliver_safely)


def logs(template_prefix=""):
    return NotificationLog.objects.filter(template_key__startswith=template_prefix)


def test_staff_booking_gets_one_receipt_with_queue_place(office, farmer, machine_type, django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=True) as callbacks:
        assert office.post(reverse("bookings:new"), booking_data(farmer, machine_type)).status_code == 302
    assert len(callbacks) == 1
    booking = Booking.objects.get()
    log = logs("booking_received:").get()
    assert log.template_key == f"booking_received:{booking.pk}"
    assert f"KS-{booking.pk}" in log.text
    assert machine_type.name in log.text
    assert "कतार में आपका नंबर 1" in log.text
    assert "मशीन तय होते ही हम बताएँगे" in log.text


def test_english_receipt_for_english_farmer(office, farmer, machine_type, django_capture_on_commit_callbacks):
    farmer.preferred_language = "en"
    farmer.save(update_fields=["preferred_language"])
    with django_capture_on_commit_callbacks(execute=True):
        office.post(reverse("bookings:new"), booking_data(farmer, machine_type))
    text = logs("booking_received:").get().text
    assert text.startswith(f"Hello {farmer.name}")
    assert "You are number 1 in the queue" in text
    assert "– Dharti Agri Rentals" in text


def test_edit_sends_only_when_machine_village_area_or_dates_change(office, farmer, machine_type, django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=True):
        office.post(reverse("bookings:new"), booking_data(farmer, machine_type))
    booking = Booking.objects.get()
    NotificationLog.objects.all().delete()
    edit_url = reverse("bookings:edit", args=[booking.pk])

    with django_capture_on_commit_callbacks(execute=True) as callbacks:
        assert office.post(edit_url, booking_data(farmer, machine_type, notes="Call first")).status_code == 302
    assert callbacks == []
    assert not logs().exists()

    with django_capture_on_commit_callbacks(execute=True):
        assert office.post(edit_url, booking_data(farmer, machine_type, area_value="20")).status_code == 302
    log = logs("booking_edited:").get()
    assert log.template_key.startswith(f"booking_edited:{booking.pk}:")
    assert "क्षेत्रफल" in log.text
    assert "मशीन" not in log.text
    assert "एकड़" in log.text


@pytest.mark.usefixtures("rained_village")
def test_scheduled_message_names_operator_and_plus91_number(office, calendar, django_capture_on_commit_callbacks, telegram):  # noqa: F811
    assignment, booking, machine, operator = calendar
    data = assignment_data(assignment, operator) | {"machine": machine.pk}
    with django_capture_on_commit_callbacks(execute=True) as callbacks:
        assert office.post(reverse("bookings:assign", args=[booking.pk]), data).status_code == 302
    assert len(callbacks) == 1
    log = logs("booking_confirmed:").get()
    assert f"KS-{booking.pk}" in log.text
    assert "Mohan" in log.text
    assert "ऑपरेटर: Mohan (+919008300001)" in log.text
    assert machine.name in log.text
    assert "09:00–11:00 बजे" in log.text


@pytest.mark.usefixtures("rained_village")
def test_replacement_says_what_changed(office, calendar, django_capture_on_commit_callbacks, telegram):  # noqa: F811
    assignment, booking, machine, operator = calendar
    assign_url = reverse("bookings:assign", args=[booking.pk])
    data = assignment_data(assignment, operator) | {"machine": machine.pk}
    with django_capture_on_commit_callbacks(execute=True):
        office.post(assign_url, data)
    with django_capture_on_commit_callbacks(execute=True):
        office.post(reverse("bookings:replan", args=[booking.pk]))
    # Same machine and operator, four hours later: only the time changed.
    later = assignment.slot.lower + timedelta(hours=4)
    moved = data | {
        "start": timezone.localtime(later).strftime("%Y-%m-%dT%H:%M"),
        "end": timezone.localtime(later + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M"),
    }
    with django_capture_on_commit_callbacks(execute=True):
        assert office.post(assign_url, moved).status_code == 302
    log = logs("booking_changed:").get()
    assert f"KS-{booking.pk} में समय बदला गया है" in log.text
    assert "में ऑपरेटर बदला" not in log.text and "में मशीन बदला" not in log.text
    assert "Mohan (+919008300001)" in log.text


def test_queued_message_gives_queue_place(office, calendar, django_capture_on_commit_callbacks, telegram):  # noqa: F811
    assignment, booking, machine, operator = calendar
    with django_capture_on_commit_callbacks(execute=True) as callbacks:
        assert office.post(reverse("bookings:replan", args=[assignment.booking_id])).status_code == 302
    assert len(callbacks) == 1
    log = logs("booking_queued:").get()
    assert f"KS-{assignment.booking_id}" in log.text
    assert "कतार में आपका नंबर" in log.text


def test_work_started_names_operator_time_and_meter(calendar, django_capture_on_commit_callbacks, telegram):  # noqa: F811
    assignment, booking, machine, operator = calendar
    assignment.booking.farmer.telegram_chat_id = 555
    assignment.booking.farmer.save(update_fields=["telegram_chat_id"])
    Booking.objects.filter(pk=assignment.booking_id).update(status=Booking.Status.SCHEDULED)
    assignment.refresh_from_db()
    with django_capture_on_commit_callbacks(execute=True) as callbacks:
        job = start_job(assignment, Decimal("120.5"))
    assert len(callbacks) == 1
    log = logs(f"work_started:{job.pk}").get()
    assert log.status == NotificationLog.Status.SENT
    assert "Ravi (+919008300000)" in log.text
    assert "120.5 घंटे" in log.text
    assert "बजे" in log.text


# ---- bill delivery ----

def make_bill(farmer):
    farmer.telegram_chat_id = 555
    farmer.save(update_fields=["telegram_chat_id"])
    bill = Bill.objects.create(
        farmer=farmer, issued_on=date(2026, 12, 1), due_date=date(2026, 12, 15), status=Bill.Status.ISSUED,
    )
    BillLine.objects.create(bill=bill, description="Tractor 1 hire", quantity=Decimal("3.5"), unit="HOUR", rate=Decimal("900"))
    return bill


def test_bill_pdf_sent_once_on_telegram_with_caption(farmer, telegram, monkeypatch):
    bill = make_bill(farmer)
    monkeypatch.setattr(delivery, "RUN_SYNC", True)
    assert delivery.deliver_bill(bill.pk) == "pdf"
    assert delivery.deliver_bill(bill.pk) == "skipped"  # replay: no second PDF
    sent = [body for path, body in telegram.calls if path.endswith("/sendDocument")]
    assert len(sent) == 1
    assert f'filename="{bill.number}.pdf"'.encode() in sent[0]
    assert b"application/pdf" in sent[0]
    assert "dharti@upi".encode() in sent[0]
    assert logs(f"bill_pdf:{bill.pk}").get().status == NotificationLog.Status.SENT
    assert not logs(f"bill_summary:{bill.pk}").exists()
    assert bill_pdf(bill)[:4] == b"%PDF"


def test_bill_text_fallback_when_rendering_raises(farmer, telegram, monkeypatch):
    bill = make_bill(farmer)
    Payment.objects.create(bill=bill, amount=Decimal("500"), method=Payment.Method.CASH, paid_at=timezone.now())

    def boom(_bill):
        raise RuntimeError("pango missing")

    monkeypatch.setattr("billing.pdf.bill_pdf", boom)
    monkeypatch.setattr(delivery, "RUN_SYNC", True)
    assert delivery.deliver_bill(bill.pk) == "text"
    text = logs(f"bill_summary:{bill.pk}").get().text
    assert bill.number in text
    assert "3.5 × ₹900 = ₹3150" in text
    assert "कुल: ₹3150" in text and "जमा: ₹500" in text and "बाकी: ₹2650" in text
    assert "dharti@upi" in text
    assert not [path for path, _ in telegram.calls if path.endswith("/sendDocument")]


def test_bill_text_fallback_when_send_document_fails(farmer, telegram, monkeypatch):
    bill = make_bill(farmer)
    telegram.outcome["send_document_ok"] = False
    monkeypatch.setattr(delivery, "RUN_SYNC", True)
    assert delivery.deliver_bill(bill.pk) == "text"
    assert logs(f"bill_pdf:{bill.pk}").get().status == NotificationLog.Status.FAILED
    assert logs(f"bill_summary:{bill.pk}").get().status == NotificationLog.Status.SENT


def test_whatsapp_gets_text_summary_without_rendering(farmer, telegram, settings, monkeypatch):
    bill = make_bill(farmer)
    settings.NOTIFY_CHANNEL = "whatsapp"
    settings.WHATSAPP_TOKEN = "test-whatsapp-token"
    settings.WHATSAPP_PHONE_NUMBER_ID = "1234"
    settings.WHATSAPP_TEMPLATES = {}

    def must_not_render(_bill):
        raise AssertionError("WhatsApp must not get a PDF")

    monkeypatch.setattr("billing.pdf.bill_pdf", must_not_render)
    monkeypatch.setattr(delivery, "RUN_SYNC", True)
    assert delivery.deliver_bill(bill.pk) == "text"
    assert logs(f"bill_summary:{bill.pk}").get().channel == NotificationLog.Channel.WHATSAPP


def test_no_telegram_chat_gets_text_summary(farmer, telegram, monkeypatch):
    bill = make_bill(farmer)
    farmer.telegram_chat_id = None
    farmer.save(update_fields=["telegram_chat_id"])
    monkeypatch.setattr(delivery, "RUN_SYNC", True)
    assert delivery.deliver_bill(bill.pk) == "text"
    assert logs(f"bill_summary:{bill.pk}").get().status == NotificationLog.Status.NO_CHANNEL


def test_bill_issue_schedules_delivery_after_commit(farmer, machine_type, django_capture_on_commit_callbacks, telegram, monkeypatch):
    """Job completion: the bill is issued inside the transaction; delivery waits for commit."""
    calls = []
    monkeypatch.setattr(delivery, "deliver_bill_async", lambda bill_id: calls.append(bill_id))
    machine = Machine.objects.create(name="Tractor 9", machine_type=machine_type)
    operator = Operator.objects.create(name="Asha", phone="9008300009", hourly_pay=200)
    operator.can_operate.add(machine_type)
    booking = Booking.objects.create(
        farmer=farmer, village=farmer.village, machine_type=machine_type,
        area_value=4, area_unit="ACRE", preferred_from=timezone.localdate(), preferred_to=timezone.localdate(),
        status=Booking.Status.SCHEDULED,
    )
    start = timezone.now().replace(minute=0, second=0, microsecond=0)
    from django.db.backends.postgresql.psycopg_any import DateTimeTZRange
    from datetime import timedelta
    assignment = Assignment.objects.create(
        booking=booking, machine=machine, operator=operator, slot=DateTimeTZRange(start, start + timedelta(hours=2)),
    )
    job = start_job(assignment, Decimal("100.00"))
    with django_capture_on_commit_callbacks(execute=True) as callbacks:
        completed = complete_job(job, Decimal("103.50"), Decimal("4.00"))
        bill = create_bill_for_job(completed)
    assert len(callbacks) == 1
    assert calls == [bill.pk]


def test_completion_survives_pdf_failure(farmer, machine_type, django_capture_on_commit_callbacks, telegram, monkeypatch, sync_bill_delivery):
    machine = Machine.objects.create(name="Tractor 8", machine_type=machine_type)
    operator = Operator.objects.create(name="Bheem", phone="9008300008", hourly_pay=200)
    operator.can_operate.add(machine_type)
    booking = Booking.objects.create(
        farmer=farmer, village=farmer.village, machine_type=machine_type,
        area_value=4, area_unit="ACRE", preferred_from=timezone.localdate(), preferred_to=timezone.localdate(),
        status=Booking.Status.SCHEDULED,
    )
    farmer.telegram_chat_id = 555
    farmer.save(update_fields=["telegram_chat_id"])
    start = timezone.now().replace(minute=0, second=0, microsecond=0)
    assignment = Assignment.objects.create(
        booking=booking, machine=machine, operator=operator, slot=DateTimeTZRange(start, start + timedelta(hours=2)),
    )

    def boom(_bill):
        raise RuntimeError("pango missing")

    monkeypatch.setattr("billing.pdf.bill_pdf", boom)
    job = start_job(assignment, Decimal("100.00"))
    with django_capture_on_commit_callbacks(execute=True):
        completed = complete_job(job, Decimal("103.50"), Decimal("4.00"))
    booking.refresh_from_db()
    assert booking.status == Booking.Status.COMPLETED
    bill = create_bill_for_job(completed)
    assert logs(f"bill_summary:{bill.pk}").get().status == NotificationLog.Status.SENT
