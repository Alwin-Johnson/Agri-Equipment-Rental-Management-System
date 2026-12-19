"""A farmer's "Nahi" flags the bill, pauses reminders, shows on Today, and staff settle it from the bill page."""

from datetime import timedelta
from decimal import Decimal

import httpx
import pytest
from django.contrib.auth.models import Group
from django.db.backends.postgresql.psycopg_any import DateTimeTZRange
from django.urls import reverse
from django.utils import timezone

from billing.models import Bill, Payment
from billing.queries import in_dispute
from billing.services import get_bill_for_job
from bookings.models import Assignment, Booking
from core.models import Machine, Operator
from notifications.models import NotificationLog
from notifications.reminders import due_reminders
from operations.models import Job
from operations.services import complete_job, start_job


@pytest.fixture
def office(client, django_user_model, db):
    group, _ = Group.objects.get_or_create(name="Admin")
    Group.objects.get_or_create(name="Owner")
    user = django_user_model.objects.create_user(username="office")
    user.groups.add(group)
    client.force_login(user)
    return client


@pytest.fixture(autouse=True)
def telegram(monkeypatch, settings):
    settings.NOTIFY_CHANNEL = "telegram"
    settings.TELEGRAM_BOT_TOKEN = "test:token"
    sent = []

    def send(transport, request):
        sent.append(request)
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
    return sent


@pytest.fixture
def disputed_bill(farmer, machine_type):
    """4 acres at ₹500 = ₹2,000, due tomorrow, and the farmer tapped "Nahi"."""
    farmer.telegram_chat_id = 111
    farmer.save(update_fields=["telegram_chat_id"])
    today = timezone.localdate()
    booking = Booking.objects.create(
        farmer=farmer, machine_type=machine_type, village=farmer.village, area_value=Decimal("4"),
        area_unit=Booking.AreaUnit.ACRE, preferred_from=today, preferred_to=today, status=Booking.Status.SCHEDULED,
    )
    start = timezone.now().replace(minute=0, second=0, microsecond=0)
    assignment = Assignment.objects.create(
        booking=booking, machine=Machine.objects.create(name="Drill 1", machine_type=machine_type),
        operator=Operator.objects.create(name="Ravi", phone="9000000010", hourly_pay=Decimal("250")),
        slot=DateTimeTZRange(start, start + timedelta(hours=2)),
    )
    job = complete_job(start_job(assignment, Decimal("100")), Decimal("103"), Decimal("4"))
    Job.objects.filter(pk=job.pk).update(farmer_confirmation=Job.FarmerConfirmation.DISPUTED, confirmed_at=timezone.now())
    bill = get_bill_for_job(job)
    Bill.objects.filter(pk=bill.pk).update(due_date=today + timedelta(days=1))
    return bill


@pytest.mark.django_db(transaction=True)
def test_disputed_bill_is_flagged_and_not_chased(office, disputed_bill):
    assert Bill.objects.filter(in_dispute(), pk=disputed_bill.pk).exists()
    assert disputed_bill not in due_reminders()[0]

    page = office.get(reverse("billing:detail", args=[disputed_bill.pk])).content.decode()
    assert "Farmer disputed this job" in page and "Resolve dispute" in page
    assert "Send reminder" not in page
    assert "Disputed" in office.get(reverse("billing:list")).content.decode()
    assert f"disputed bill {disputed_bill.number}" in office.get("/").content.decode()

    office.post(reverse("billing:remind", args=[disputed_bill.pk]))
    assert not NotificationLog.objects.filter(template_key=f"bill_reminder:{disputed_bill.pk}").exists()


@pytest.mark.django_db(transaction=True)
def test_resolving_changes_the_bill_and_tells_the_farmer(office, disputed_bill, telegram):
    url = reverse("billing:resolve-dispute", args=[disputed_bill.pk])
    response = office.post(url, {"quantity": "3.5", "note": "Farmer and operator agree on 3.5 acres."})
    assert response.status_code == 302

    disputed_bill.refresh_from_db()
    assert disputed_bill.total == Decimal("1750.00")
    assert disputed_bill.status == Bill.Status.ISSUED
    assert disputed_bill.dispute_resolved_at and "3.5 acres" in disputed_bill.dispute_note
    assert not Bill.objects.filter(in_dispute(), pk=disputed_bill.pk).exists()
    assert disputed_bill in due_reminders()[0]  # reminders resume once it's settled

    log = NotificationLog.objects.get(template_key=f"dispute_resolved:{disputed_bill.pk}")
    assert log.status == NotificationLog.Status.SENT and "₹1750.00" in log.text
    assert "Dispute resolved" in office.get(reverse("billing:detail", args=[disputed_bill.pk])).content.decode()

    # A second resolve does nothing.
    office.post(url, {"quantity": "1", "note": "again"})
    disputed_bill.refresh_from_db()
    assert disputed_bill.total == Decimal("1750.00")


@pytest.mark.django_db(transaction=True)
def test_resolve_cannot_go_below_what_is_paid(office, disputed_bill):
    Payment.objects.create(bill=disputed_bill, amount=Decimal("1000"), method=Payment.Method.CASH, paid_at=timezone.now())
    url = reverse("billing:resolve-dispute", args=[disputed_bill.pk])

    page = office.post(url, {"quantity": "1", "note": "too low"}).content.decode()
    assert "already paid" in page
    disputed_bill.refresh_from_db()
    assert disputed_bill.total == Decimal("2000.00") and disputed_bill.dispute_resolved_at is None

    office.post(url, {"quantity": "2", "note": "Two acres, already paid in cash."})
    disputed_bill.refresh_from_db()
    assert disputed_bill.total == Decimal("1000.00") and disputed_bill.status == Bill.Status.PAID


@pytest.mark.django_db(transaction=True)
def test_waiving_an_unpaid_bill_cancels_it(office, disputed_bill):
    office.post(reverse("billing:resolve-dispute", args=[disputed_bill.pk]), {"quantity": "0", "note": "Machine broke, no charge."})
    disputed_bill.refresh_from_db()
    assert disputed_bill.total == Decimal("0.00") and disputed_bill.status == Bill.Status.CANCELLED


@pytest.mark.django_db(transaction=True)
def test_recording_a_payment_tells_the_farmer(office, disputed_bill):
    url = reverse("billing:detail", args=[disputed_bill.pk])
    paid_at = timezone.localtime().strftime("%Y-%m-%dT%H:%M")
    office.post(url, {"amount": "500", "method": "CASH", "paid_at": paid_at})
    office.post(url, {"amount": "1500", "method": "UPI", "paid_at": paid_at})

    texts = list(NotificationLog.objects.filter(template_key__startswith="payment_received:").order_by("pk").values_list("text", flat=True))
    assert len(texts) == 2
    assert "₹500.00" in texts[0] and "₹1500.00 अभी बाकी" in texts[0]
    assert "पूरा बिल चुका दिया गया" in texts[1]
