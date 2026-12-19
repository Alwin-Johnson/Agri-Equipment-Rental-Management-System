from collections import defaultdict
from datetime import date, datetime, time, timedelta
from decimal import Decimal, ROUND_HALF_UP

from django.db.backends.postgresql.psycopg_any import DateTimeTZRange
from django.db.models import Sum
from django.db.models.functions import TruncMonth
from django.utils import timezone

from billing.models import Bill, BillLine, Loan, LoanPayment, Payment, SubsidyClaim
from billing.queries import UNPAID, collection_summary, with_balances
from bookings.models import Assignment
from core.models import Machine
from operations.models import DieselFill, Job, ServiceLog

from .templatetags.ks import inr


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


# Bar chart layout in px: a label line, then one bar line per series.
LABEL_HEIGHT, BAR_STEP, ROW_GAP = 20, 16, 10
TOP_VILLAGES = 8


def hours_text(hours):
    return f"{hours.normalize():f} h"


def bar_chart(title, rows, empty, series=("",), fmt=inr):
    """Lay out rows of (label, values) as horizontal bars for templates/dashboard/bar_chart.html.

    Bar widths are percentages of the largest value, so it fills the bar area and zero draws no bar.
    Each value is drawn on its own line, labelled with its series name. No positive value gives no rows.
    """
    top = max((value for _, values in rows for value in values), default=ZERO)
    if top <= 0:
        return {"title": title, "empty": empty, "rows": []}
    laid_out, summary, y = [], [], 0
    for label, values in rows:
        texts = [f"{name} {fmt(value)}".strip() for name, value in zip(series, values)]
        laid_out.append({"label": label, "y": y + 14, "bars": [
            {
                "width": (Decimal(max(value, 0)) * 100 / top).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP),
                "y": y + LABEL_HEIGHT + index * BAR_STEP, "text_y": y + LABEL_HEIGHT + index * BAR_STEP + 10,
                "text": text, "series": index,
            }
            for index, (value, text) in enumerate(zip(values, texts))
        ]})
        summary.append(f"{label} {', '.join(texts)}")
        y += LABEL_HEIGHT + len(values) * BAR_STEP + ROW_GAP
    return {
        "title": title, "empty": empty, "rows": laid_out, "height": y - ROW_GAP,
        "label": f"{title}: {'; '.join(summary)}.",
    }


def income_rows(lines, first, last, period):
    """Billed income per day, or per month across a season."""
    if period != "season":
        totals = totals_by(lines, "bill__issued_on", "amount")
        days = [first + timedelta(days=offset) for offset in range((last - first).days + 1)]
        return [(f"{day:%a} {day.day} {day:%b}", [totals.get(day, ZERO)]) for day in days]
    totals = totals_by(lines.annotate(month=TruncMonth("bill__issued_on")), "month", "amount")
    rows, month = [], first.replace(day=1)
    while month <= last:
        rows.append((f"{month:%b %Y}", [totals.get(month, ZERO)]))
        month = month_due(month.year * 12 + month.month, 1)
    return rows


def totals_by(queryset, field, amount):
    return dict(queryset.order_by().values_list(field).annotate(total=Sum(amount)))


def machine_results(lines, first, last, start, end, today):
    income = totals_by(lines.filter(job__isnull=False), "job__assignment__machine_id", "amount")
    diesel = totals_by(DieselFill.objects.filter(filled_at__gte=start, filled_at__lt=end), "machine_id", "cost")
    service = totals_by(ServiceLog.objects.filter(done_on__range=(first, last)), "machine_id", "cost")
    booked = defaultdict(Decimal)
    elapsed_end = datetime.combine(today + timedelta(days=1), time.min, tzinfo=start.tzinfo)
    slots = Assignment.objects.filter(is_active=True, slot__overlap=DateTimeTZRange(start, elapsed_end))
    for machine_id, slot in slots.values_list("machine_id", "slot"):
        duration = min(slot.upper or end, end) - max(slot.lower or start, start)
        seconds = Decimal(duration.days * 86400 + duration.seconds) + Decimal(duration.microseconds).scaleb(-6)
        booked[machine_id] += seconds / 3600

    capacity = 10 * ((today - first).days + 1)
    rows = []
    for machine in Machine.objects.order_by("name", "pk"):
        revenue = income.get(machine.pk, ZERO)
        cost = diesel.get(machine.pk, ZERO) + service.get(machine.pk, ZERO)
        hours = booked[machine.pk]
        rows.append({
            "machine": machine, "income": revenue, "cost": cost, "net": revenue - cost,
            "hours": hours.quantize(HUNDREDTH, rounding=ROUND_HALF_UP),
            "available_hours": capacity,
            "busy": int(min(Decimal(100), hours * 100 / capacity).to_integral_value(rounding=ROUND_HALF_UP)),
            "idle": hours == 0,
        })
    return sorted(rows, key=lambda row: -row["net"])


def operator_results(start, end):
    hours_by_operator = defaultdict(Decimal)
    jobs = Job.objects.filter(
        assignment__is_active=True, ended_at__gte=start, ended_at__lt=end,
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


def business_report(today, period):
    first, last = period_bounds(today, period)
    tz = timezone.get_default_timezone()
    start = datetime.combine(first, time.min, tzinfo=tz)
    end = datetime.combine(last + timedelta(days=1), time.min, tzinfo=tz)

    bills = Bill.objects.filter(issued_on__range=(first, last)).exclude(
        status__in=(Bill.Status.DRAFT, Bill.Status.CANCELLED),
    )
    lines = BillLine.objects.filter(bill__in=bills)
    payments = Payment.objects.filter(paid_at__gte=start, paid_at__lt=end).exclude(
        bill__status__in=(Bill.Status.DRAFT, Bill.Status.CANCELLED),
    )
    unpaid = with_balances(Bill.objects.select_related("farmer__village")).filter(
        status__in=UNPAID, outstanding__gt=0,
    )
    villages = collection_summary(unpaid, today)["villages"]
    machines = machine_results(lines, first, last, start, end, today)
    return {
        "first": first, "last": last,
        "billed": lines.aggregate(total=Sum("amount", default=ZERO))["total"],
        "collected": payments.aggregate(total=Sum("amount", default=ZERO))["total"],
        "owed": unpaid.filter(pk__in=bills).aggregate(total=Sum("outstanding", default=ZERO))["total"],
        "villages": villages,
        "machines": machines,
        "loans": loan_results(today),
        "claims": SubsidyClaim.objects.select_related("machine"),
        "operators": operator_results(start, end),
        "income_chart": bar_chart(
            "Income billed", income_rows(lines, first, last, period), "No income billed in this period.",
        ),
        "village_chart": bar_chart(
            "Villages owing the most", [(village.name, [balance]) for village, balance in villages[:TOP_VILLAGES]],
            "No outstanding village balances.",
        ),
        "machine_money_chart": bar_chart(
            "Income and running cost",
            [(str(row["machine"]), [row["income"], row["cost"]])
             for row in sorted(machines, key=lambda row: (-row["income"], -row["cost"]))],
            "No income or running cost for this period.", series=("Income", "Cost"),
        ),
        "machine_hours_chart": bar_chart(
            "Booked hours",
            [(str(row["machine"]), [row["hours"]]) for row in sorted(machines, key=lambda row: -row["hours"])],
            "No machine hours booked for this period.", fmt=hours_text,
        ),
    }
