from datetime import date
from decimal import Decimal

from django.utils import timezone

from billing.models import Bill, BillLine, Payment


def test_bill_line_amount_and_bill_balance(farmer):
    bill = Bill.objects.create(farmer=farmer, issued_on=date(2026, 7, 1), due_date=date(2026, 7, 15))
    line = BillLine.objects.create(
        bill=bill, description="Seed drill", quantity=Decimal("2.50"),
        unit=BillLine.Unit.ACRE, rate=Decimal("500.00"),
    )
    BillLine.objects.create(
        bill=bill, description="Sprayer", quantity=Decimal("1.00"),
        unit=BillLine.Unit.DAY, rate=Decimal("300.00"),
    )
    for amount in (Decimal("400.00"), Decimal("100.00")):
        Payment.objects.create(bill=bill, amount=amount, method=Payment.Method.UPI, paid_at=timezone.now())

    line.refresh_from_db()
    assert line.amount == Decimal("1250.00")
    assert bill.total == Decimal("1550.00")
    assert bill.amount_paid == Decimal("500.00")
    assert bill.balance == Decimal("1050.00")


def test_bill_number_is_generated_in_issue_year_sequence(farmer):
    first = Bill.objects.create(farmer=farmer, issued_on=date(2026, 7, 1), due_date=date(2026, 7, 15))
    second = Bill.objects.create(farmer=farmer, issued_on=date(2026, 7, 2), due_date=date(2026, 7, 16))
    next_year = Bill.objects.create(farmer=farmer, issued_on=date(2027, 1, 1), due_date=date(2027, 1, 15))

    assert first.number == "KS-2026-00001"
    assert second.number == "KS-2026-00002"
    assert next_year.number == "KS-2027-00001"
