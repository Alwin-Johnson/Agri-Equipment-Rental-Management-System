from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from django.utils import timezone

from billing.models import Bill, BillLine, Loan, LoanPayment, Payment
from bookings.models import Assignment, Booking
from core.models import Machine, Operator
from dashboard.business import business_report, loan_results, period_bounds
from operations.models import Job, ServiceLog


@pytest.mark.parametrize(("today", "first", "last"), [
    (date(2026, 7, 10), date(2026, 6, 1), date(2026, 10, 31)),
    (date(2026, 1, 10), date(2025, 11, 1), date(2026, 5, 31)),
    (date(2026, 11, 1), date(2026, 11, 1), date(2027, 5, 31)),
])
def test_season_bounds(today, first, last):
    assert period_bounds(today, "season") == (first, last)


def test_day_and_week_bounds():
    today = date(2026, 7, 10)
    assert period_bounds(today, "today") == (today, today)
    assert period_bounds(today, "week") == (date(2026, 7, 6), date(2026, 7, 12))


def test_billed_collected_owed_and_operator_pay(farmer, machine_type):
    start = datetime(2026, 7, 10, 0, tzinfo=timezone.get_default_timezone())
    today = start.date()
    machine = Machine.objects.create(name="Working machine", machine_type=machine_type)
    idle = Machine.objects.create(name="Idle machine", machine_type=machine_type)
    operator = Operator.objects.create(name="Ravi", phone="9876543210", hourly_pay=Decimal("225.25"))
    booking = Booking.objects.create(
        farmer=farmer, village=farmer.village, machine_type=machine_type,
        preferred_from=today, preferred_to=today, area_value=2, area_unit=Booking.AreaUnit.ACRE,
    )
    active = Assignment.objects.create(
        booking=booking, machine=machine, operator=operator,
        slot=(start - timedelta(hours=1), start + timedelta(hours=3)),
    )
    inactive = Assignment.objects.create(
        booking=booking, machine=idle, operator=operator, is_active=False,
        slot=(start, start + timedelta(hours=2)),
    )
    job, _ = [
        Job.objects.create(
            assignment=assignment, ended_at=start + timedelta(hours=1),
            start_hour_meter=11, end_hour_meter=Decimal("12.50"),
        ) for assignment in (active, inactive)
    ]
    bill = Bill.objects.create(farmer=farmer, issued_on=today, due_date=today, status=Bill.Status.PARTLY_PAID)
    BillLine.objects.create(bill=bill, job=job, quantity=2, unit=BillLine.Unit.ACRE, rate=500)
    Payment.objects.create(bill=bill, amount=250, method=Payment.Method.CASH, paid_at=start)

    report = business_report(today, "today")
    assert (report["billed"], report["collected"], report["owed"]) == (1000, 250, 750)
    assert report["villages"] == [(farmer.village, Decimal(750))]
    assert report["operators"] == [{"operator": operator, "hours": Decimal("1.50"), "amount": Decimal("337.88")}]


def test_business_defaults_to_week_and_marks_negative_net(client, django_user_model, machine_type):
    client.force_login(django_user_model.objects.create_superuser(username="owner"))
    machine = Machine.objects.create(name="Tractor", machine_type=machine_type)
    Machine.objects.create(name="Spare tractor", machine_type=machine_type)
    ServiceLog.objects.create(machine=machine, done_on=timezone.localdate(), cost=3600, engine_hours_at_service=10)

    response = client.get("/business/")
    assert response.status_code == 200
    assert response.context["period"] == "week"
    html = response.content.decode()
    assert 'href="?period=week&amp;tab=overview" aria-current="page"' in html
    assert "This week: ₹0 billed" in html
    assert '<td data-label="Profit" class="r danger-text">−₹3,600</td>' in html
    assert '<td data-label="Profit" class="r">₹0</td>' in html


def test_loan_rolls_next_due_at_full_month_payment(machine_type):
    machine = Machine.objects.create(name="Tractor", machine_type=machine_type)
    loan = Loan.objects.create(
        machine=machine, lender="Cooperative", principal=10000, emi_amount=1000,
        emi_day_of_month=12, start_date=date(2026, 11, 15), tenure_months=2,
    )
    today = date(2026, 12, 13)
    LoanPayment.objects.create(loan=loan, paid_on=today, amount=500)
    assert loan_results(today) == [{"loan": loan, "next_due": date(2026, 12, 12), "status": "Unpaid"}]
    LoanPayment.objects.create(loan=loan, paid_on=today, amount=500)
    assert loan_results(today) == [{"loan": loan, "next_due": date(2027, 1, 12), "status": "Paid"}]
    assert loan_results(date(2027, 2, 1)) == [{"loan": loan, "next_due": None, "status": "Not due"}]
