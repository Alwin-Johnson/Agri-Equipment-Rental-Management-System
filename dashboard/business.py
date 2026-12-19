from collections import defaultdict
from datetime import date, datetime, time, timedelta
from decimal import Decimal, ROUND_HALF_UP

from django.db.models import Sum
from django.db.models.functions import TruncMonth
from django.utils import timezone

from billing.models import Bill, BillLine, Loan, LoanPayment, Payment, SubsidyClaim
from billing.queries import UNPAID, collection_summary, with_balances
from operations.models import Job


PERIODS = {"today": "Today", "week": "This week", "season": "This season"}
ZERO = Decimal(0)
HUNDREDTH = Decimal("0.01")


def period_bounds(today, period):
    """Return the first and last calendar dates, both inclusive."""
    if period == "today":
        return today, today
    if period == "week":
        monday = today - timedelta(days=today.weekday())
        return monday, monday + timedelta(days=6)
    if 6 <= today.month <= 10:
        return date(today.year, 6, 1), date(today.year, 10, 31)
    year = today.year if today.month >= 11 else today.year - 1
    return date(year, 11, 1), date(year + 1, 5, 31)


def totals_by(queryset, field, amount):
    return dict(queryset.order_by().values_list(field).annotate(total=Sum(amount)))


def finished_jobs(start, end):
    """Jobs that ended in the window, on an assignment that is still the active one."""
    return Job.objects.filter(assignment__is_active=True, ended_at__gte=start, ended_at__lt=end)


def operator_results(start, end):
    hours_by_operator = defaultdict(Decimal)
    jobs = finished_jobs(start, end).filter(
        start_hour_meter__isnull=False, end_hour_meter__isnull=False,
    ).select_related("assignment__operator")
    for job in jobs:
        hours_by_operator[job.assignment.operator] += max(ZERO, job.hours_worked)
    return [
        {"operator": operator, "hours": hours, "amount": (hours * operator.hourly_pay).quantize(
            HUNDREDTH, rounding=ROUND_HALF_UP,
        )}
        for operator, hours in sorted(hours_by_operator.items(), key=lambda row: (row[0].name, row[0].pk))
    ]


def month_due(month, day):
    year, index = divmod(month, 12)
    return date(year, index + 1, day)


def loan_results(today):
    month_start = today.replace(day=1)
    current = today.year * 12 + today.month - 1
    next_month = month_due(current + 1, 1)
    payments = totals_by(LoanPayment.objects.filter(
        paid_on__gte=month_start, paid_on__lt=next_month, paid_on__lte=today,
    ), "loan_id", "amount")

    rows = []
    for loan in Loan.objects.select_related("machine"):
        first = loan.start_date.year * 12 + loan.start_date.month - 1
        if loan.start_date.day > loan.emi_day_of_month:
            first += 1
        end = first + loan.tenure_months
        due_this_month = first <= current < end
        paid = due_this_month and payments.get(loan.pk, ZERO) >= loan.emi_amount
        next_due = max(first, current + int(paid))
        rows.append({
            "loan": loan,
            "next_due": month_due(next_due, loan.emi_day_of_month) if next_due < end else None,
            "status": "Paid" if paid else "Unpaid" if due_this_month else "Not due",
        })
    return rows


def day_window(first, last):
    tz = timezone.get_default_timezone()
    return (
        datetime.combine(first, time.min, tzinfo=tz),
        datetime.combine(last + timedelta(days=1), time.min, tzinfo=tz),
    )


def period_money(first, last):
    """Bills issued, lines and payments for a period. Drafts and cancelled bills never count."""
    start, end = day_window(first, last)
    bills = Bill.objects.filter(issued_on__range=(first, last)).exclude(
        status__in=(Bill.Status.DRAFT, Bill.Status.CANCELLED),
    )
    lines = BillLine.objects.filter(bill__in=bills)
    payments = Payment.objects.filter(paid_at__gte=start, paid_at__lt=end).exclude(
        bill__status__in=(Bill.Status.DRAFT, Bill.Status.CANCELLED),
    )
    return {
        "bills": bills, "lines": lines, "payments": payments,
        "billed": lines.aggregate(total=Sum("amount", default=ZERO))["total"],
        "collected": payments.aggregate(total=Sum("amount", default=ZERO))["total"],
    }


def unpaid_bills():
    return with_balances(Bill.objects.select_related("farmer__village")).filter(
        status__in=UNPAID, outstanding__gt=0,
    )


def business_report(today, period):
    first, last = period_bounds(today, period)
    start, end = day_window(first, last)
    money = period_money(first, last)
    unpaid = unpaid_bills()
    return {
        "first": first, "last": last,
        "billed": money["billed"],
        "collected": money["collected"],
        "owed": unpaid.filter(pk__in=money["bills"]).aggregate(total=Sum("outstanding", default=ZERO))["total"],
        "villages": collection_summary(unpaid, today)["villages"],
        "loans": loan_results(today),
        "claims": SubsidyClaim.objects.select_related("machine"),
        "operators": operator_results(start, end),
    }
