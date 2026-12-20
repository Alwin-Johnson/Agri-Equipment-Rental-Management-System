from datetime import date
from decimal import Decimal

import pytest
from asgiref.sync import async_to_sync
from django.urls import reverse
from django.utils import timezone

from billing.models import Bill, BillLine, Payment
from billing.pdf import statement_html
from tests.test_bill_pdf import DocumentCapturingRequest, _login, bill, hindi_farmer, linked  # noqa: F401
from tests.test_bot_e2e import _UpdateFactory, _drive_app, _inline_callbacks


@pytest.fixture
def second_bill(hindi_farmer):
    bill = Bill.objects.create(
        farmer=hindi_farmer, issued_on=date(2026, 12, 5), due_date=date(2026, 12, 20), status=Bill.Status.ISSUED,
    )
    BillLine.objects.create(bill=bill, description="Combine", quantity=Decimal("2"), unit="ACRE", rate=Decimal("2000"))
    return bill


def test_statement_lists_every_unpaid_bill_with_lines_and_one_total(bill, second_bill):
    paid = Bill.objects.create(farmer=bill.farmer, issued_on=date(2026, 11, 1), due_date=date(2026, 11, 15), status=Bill.Status.PAID)
    BillLine.objects.create(bill=paid, description="Old job", quantity=1, unit="DAY", rate=Decimal("300"))
    Payment.objects.create(bill=paid, amount=Decimal("300"), method=Payment.Method.CASH, paid_at=timezone.now())

    html = statement_html(bill.farmer)
    assert bill.number in html and second_bill.number in html and paid.number not in html
    for text in ("Tractor 1", "3.50 घंटा / hour", "12 एकड़ / acre", "Combine"):
        assert text in html
    # 3,150 + 18,000 + 1,400 - 5,000 paid on the first bill, plus 4,000 on the second.
    assert "₹21,550" in html


def test_staff_open_the_statement_from_the_farmer_page(client, bill):
    _login(client, "Admin")
    url = reverse("billing:statement", args=[bill.farmer_id])
    assert url in client.get(reverse("core:farmer-detail", args=[bill.farmer_id])).content.decode()
    response = client.get(url)
    assert response.status_code == 200 and bill.number in response.content.decode()


@pytest.mark.django_db(transaction=True)
def test_bot_sends_all_bills_as_one_statement(monkeypatch, linked, bill, second_bill):
    monkeypatch.setattr("bot.handlers.farmer_records.statement_pdf", lambda farmer: b"%PDF-statement")
    fake = DocumentCapturingRequest()
    updates = _UpdateFactory()

    async def scenario(feed):
        await feed(updates.callback(111, "menu:bills", language_code="en"))
        assert "bill:statement" in _inline_callbacks(fake.screens(111)[-1])
        await feed(updates.callback(111, "bill:statement", language_code="en"))

    async_to_sync(_drive_app)(fake, scenario)
    params, files = fake.documents[0]
    assert params["chat_id"] == 111 and "one statement" in params["caption"]
    filename, content = next(iter(files.values()))[:2]
    assert filename == f"statement-{linked.pk}.pdf" and content == b"%PDF-statement"
