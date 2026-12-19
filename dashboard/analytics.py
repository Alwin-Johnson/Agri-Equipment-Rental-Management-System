"""Owner analytics for the Business page.

Every figure is for one reporting window, and only days up to and including today count as elapsed, so
future days in "this week" or "this season" never drag a rate down. All maths is Decimal. A rate whose
denominator is 0 is None, which the templates show as "—".
"""
from collections import defaultdict
from datetime import datetime, time, timedelta
from decimal import Decimal, ROUND_HALF_UP
from statistics import median

from django.db.backends.postgresql.psycopg_any import DateTimeTZRange
from django.db.models import Count, Exists, Max, Min, OuterRef, Sum
from django.utils import timezone

from billing.models import Bill, BillLine, Payment
from billing.queries import in_dispute, with_balances
from bookings.models import Assignment, Booking
from bookings.scheduling import CLOSE_HOUR, OPEN_HOUR
from core.models import Machine, MachineType
from operations.diesel_check import tolerance
from operations.models import Breakdown, DieselFill, ServiceLog

from .business import HUNDREDTH, ZERO, day_window, finished_jobs, period_bounds, period_money, totals_by, unpaid_bills


TENTH = Decimal("0.1")
HOURS_PER_DAY = CLOSE_HOUR - OPEN_HOUR
IDLE_BELOW = Decimal(20)
AGEING = (("0–30 days", 0, 30), ("31–60 days", 31, 60), ("61–90 days", 61, 90), ("Over 90 days", 91, None))
PREVIOUS_LABELS = {"today": "yesterday", "week": "last week", "season": "last season"}
NOT_BILLED = (Bill.Status.DRAFT, Bill.Status.CANCELLED)


def ratio(numerator, denominator, places=HUNDREDTH):
    if not denominator:
        return None
    return (Decimal(numerator) / Decimal(denominator)).quantize(places, rounding=ROUND_HALF_UP)


def percent(numerator, denominator):
    if not denominator:
        return None
    return (Decimal(numerator) * 100 / Decimal(denominator)).quantize(TENTH, rounding=ROUND_HALF_UP)


def previous_bounds(today, period, first):
    """The window of the same kind immediately before this one."""
    if period == "season":
        return period_bounds(first - timedelta(days=1), "season")
    length = 7 if period == "week" else 1
    return first - timedelta(days=length), first - timedelta(days=1)


class Window:
    """A reporting period and the part of it that has already happened."""

    def __init__(self, first, last, today):
        self.first, self.last = first, last
        self.start, self.end = day_window(first, last)
        elapsed_last = min(today, last)
        self.days = max(0, (elapsed_last - first).days + 1)
        self.elapsed_end = day_window(first, elapsed_last)[1]


def seconds_in_hours(duration):
    seconds = Decimal(duration.days * 86400 + duration.seconds) + Decimal(duration.microseconds).scaleb(-6)
    return seconds / 3600


def booked_hours(window):
    """Active-assignment hours per machine that fall inside the elapsed part of the window."""
    booked = defaultdict(Decimal)
    if not window.days:
        return booked
    slots = Assignment.objects.filter(
        is_active=True, slot__overlap=DateTimeTZRange(window.start, window.elapsed_end),
    )
    for machine_id, slot in slots.values_list("machine_id", "slot"):
        duration = min(slot.upper or window.elapsed_end, window.elapsed_end) - max(slot.lower or window.start, window.start)
        booked[machine_id] += seconds_in_hours(duration)
    return booked


def fleet_machines():
    return list(Machine.objects.exclude(status=Machine.Status.RETIRED).select_related("machine_type").order_by("name", "pk"))


def fleet_utilisation(window, booked, machines):
    available = HOURS_PER_DAY * window.days * len(machines)
    return percent(sum((booked[machine.pk] for machine in machines), ZERO), available)


def job_hours(job):
    return max(ZERO, job.hours_worked) if job.hours_worked is not None else ZERO


def machine_rows(window, lines, booked, machines):
    """One row per machine that is not retired: utilisation, profit, diesel efficiency and breakdowns."""
    income = totals_by(lines.filter(job__isnull=False), "job__assignment__machine_id", "amount")
    fills = DieselFill.objects.filter(filled_at__gte=window.start, filled_at__lt=window.end)
    diesel = totals_by(fills, "machine_id", "cost")
    litres = totals_by(fills, "machine_id", "litres")
    service = totals_by(ServiceLog.objects.filter(done_on__range=(window.first, window.last)), "machine_id", "cost")
    breakdowns = dict(Breakdown.objects.filter(
        reported_at__gte=window.start, reported_at__lt=window.end,
    ).order_by().values_list("machine_id").annotate(total=Count("pk")))

    hours, acres, pay = defaultdict(Decimal), defaultdict(Decimal), defaultdict(Decimal)
    for job in finished_jobs(window.start, window.end).select_related("assignment__operator"):
        machine_id = job.assignment.machine_id
        worked = job_hours(job)
        hours[machine_id] += worked
        pay[machine_id] += worked * job.assignment.operator.hourly_pay
        acres[machine_id] += job.acres_covered or ZERO

    available = HOURS_PER_DAY * window.days
    rows = []
    for machine in machines:
        pk = machine.pk
        utilisation = percent(booked[pk], available)
        revenue = income.get(pk, ZERO)
        operator_pay = pay[pk].quantize(HUNDREDTH, rounding=ROUND_HALF_UP)
        diesel_cost, service_cost = diesel.get(pk, ZERO), service.get(pk, ZERO)
        count = breakdowns.get(pk, 0)
        rows.append({
            "machine": machine,
            "booked": booked[pk].quantize(HUNDREDTH, rounding=ROUND_HALF_UP),
            "available": available,
            "utilisation": utilisation,
            "bar": int(min(Decimal(100), utilisation or ZERO).to_integral_value(rounding=ROUND_HALF_UP)),
            "idle": utilisation is not None and utilisation < IDLE_BELOW,
            "income": revenue, "diesel": diesel_cost, "service": service_cost, "pay": operator_pay,
            "profit": revenue - diesel_cost - service_cost - operator_pay,
            "hours": hours[pk], "acres": acres[pk], "litres": litres.get(pk, ZERO),
            "litres_per_hour": ratio(litres.get(pk, ZERO), hours[pk]),
            "norm": machine.machine_type.expected_litres_per_hour,
            "over_norm": over_norm(ratio(litres.get(pk, ZERO), hours[pk]), machine.machine_type.expected_litres_per_hour),
            "litres_per_acre": ratio(litres.get(pk, ZERO), acres[pk]),
            "breakdowns": count,
            "hours_between_breakdowns": ratio(hours[pk], count) if hours[pk] else None,
        })
    return sorted(rows, key=lambda row: (-row["profit"], row["machine"].name, row["machine"].pk))


def over_norm(litres_per_hour, norm):
    """True when the machine burns more per hour than its norm allows, with the same tolerance as the diesel check."""
    if litres_per_hour is None or norm is None:
        return False
    return litres_per_hour > norm * tolerance()


def job_days(job):
    if job.started_at and job.ended_at:
        return (timezone.localtime(job.ended_at).date() - timezone.localtime(job.started_at).date()).days + 1
    return 1


def type_earnings(lines):
    """Income from the period's job lines per machine type, over the type's own billing unit."""
    income = defaultdict(Decimal)
    jobs = defaultdict(dict)
    for line in lines.filter(job__isnull=False).select_related("job__assignment__machine"):
        type_id = line.job.assignment.machine.machine_type_id
        income[type_id] += line.amount
        jobs[type_id][line.job_id] = line.job

    rows = []
    for machine_type in MachineType.objects.order_by("name", "pk"):
        used = jobs[machine_type.pk].values()
        unit = machine_type.billing_unit
        if unit == MachineType.BillingUnit.HOUR:
            quantity = sum((job.billable_hours or ZERO for job in used), ZERO)
        elif unit == MachineType.BillingUnit.ACRE:
            quantity = sum((job.acres_covered or ZERO for job in used), ZERO)
        else:
            quantity = Decimal(sum(job_days(job) for job in used))
        rows.append({
            "type": machine_type, "income": income[machine_type.pk], "quantity": quantity,
            "per_unit": ratio(income[machine_type.pk], quantity),
        })
    return rows


def reach(window):
    jobs = list(finished_jobs(window.start, window.end).values_list(
        "acres_covered", "assignment__booking__farmer_id", "assignment__booking__village_id",
    ))
    return {
        "acres": sum((acres or ZERO for acres, _, _ in jobs), ZERO),
        "farmers": len({farmer for _, farmer, _ in jobs}),
        "villages": len({village for _, _, village in jobs}),
    }


def demand(window):
    bookings = Booking.objects.filter(created_at__gte=window.start, created_at__lt=window.end)
    created = bookings.count()
    cancelled = bookings.filter(status=Booking.Status.CANCELLED).count()

    waits = []
    for booking_created, first_assigned in bookings.annotate(
        first_assigned=Min("assignments__created_at"),
    ).filter(first_assigned__isnull=False).values_list("created_at", "first_assigned"):
        waits.append(Decimal((first_assigned - booking_created).total_seconds()) / 86400)

    farmers = set(bookings.values_list("farmer_id", flat=True))
    returning = Booking.objects.filter(farmer_id__in=farmers, created_at__lt=window.start).values("farmer_id").distinct().count()
    villages = bookings.order_by().values("village__name").annotate(total=Count("pk")).order_by("-total", "village__name")
    return {
        "created": created, "cancelled": cancelled,
        "cancellation_rate": percent(cancelled, created),
        "waited": len(waits),
        "average_wait": ratio(sum(waits, ZERO), len(waits), TENTH),
        "median_wait": ratio(median(waits), 1, TENTH) if waits else None,
        "farmers": len(farmers), "returning_farmers": returning,
        "repeat_share": percent(returning, len(farmers)),
        "top_villages": [(row["village__name"], row["total"]) for row in villages[:5]],
    }


def queue_length():
    """Open bookings nobody has been assigned to yet. This is right now, not per period."""
    active = Assignment.objects.filter(booking_id=OuterRef("pk"), is_active=True)
    return Booking.objects.filter(
        status__in=(Booking.Status.REQUESTED, Booking.Status.QUEUED),
    ).exclude(Exists(active)).count()


def collection_rate(window, money):
    """Collected in the period over what was still owed at its start plus what it billed."""
    older = Bill.objects.filter(issued_on__lt=window.first).exclude(status__in=NOT_BILLED)
    billed_before = BillLine.objects.filter(bill__in=older).aggregate(total=Sum("amount", default=ZERO))["total"]
    paid_before = Payment.objects.filter(bill__in=older, paid_at__lt=window.start).aggregate(
        total=Sum("amount", default=ZERO),
    )["total"]
    opening = billed_before - paid_before
    return opening, percent(money["collected"], opening + money["billed"])


def average_days_to_pay(window):
    """Bills whose last payment, the one that cleared them, landed in the window."""
    cleared = with_balances(Bill.objects.exclude(status__in=NOT_BILLED)).filter(
        outstanding__lte=0, paid_amount__gt=0,
    ).annotate(last_paid=Max("payments__paid_at")).filter(last_paid__gte=window.start, last_paid__lt=window.end)
    days = [(timezone.localtime(bill.last_paid).date() - bill.issued_on).days for bill in cleared]
    return len(days), ratio(sum(days), len(days), TENTH)


def dues(today, window, money):
    unpaid = list(unpaid_bills())
    total = sum((bill.outstanding for bill in unpaid), ZERO)
    buckets = []
    for label, low, high in AGEING:
        amount = sum((bill.outstanding for bill in unpaid if low <= (today - bill.issued_on).days and (
            high is None or (today - bill.issued_on).days <= high)), ZERO)
        buckets.append({"label": label, "amount": amount, "share": percent(amount, total)})
    disputed = unpaid_bills().filter(in_dispute())
    opening, rate = collection_rate(window, money)
    paid_count, average_days = average_days_to_pay(window)
    return {
        "total": total, "buckets": buckets,
        "paid_count": paid_count, "average_days_to_pay": average_days,
        "opening": opening, "collection_rate": rate,
        "disputed": disputed.aggregate(total=Sum("outstanding", default=ZERO))["total"],
        "disputed_count": disputed.count(),
    }


def headline(window, money, booked, machines, people, asked):
    """The numbers compared with the previous period."""
    return {
        "billed": money["billed"], "collected": money["collected"],
        "utilisation": fleet_utilisation(window, booked, machines),
        "acres": people["acres"], "farmers": people["farmers"],
        "cancellation_rate": asked["cancellation_rate"],
        "collection_rate": collection_rate(window, money)[1],
        "average_wait": asked["average_wait"],
    }


# Where a rise is bad news.
WORSE_WHEN_UP = {"cancellation_rate", "average_wait"}


def change(key, current, previous, label):
    """"↑ 12% vs last week", coloured by meaning. Nothing when there is nothing to compare with."""
    if current is None or not previous:
        return None
    current, previous = Decimal(current), Decimal(previous)
    moved = ((current - previous) * 100 / previous).quantize(Decimal(1), rounding=ROUND_HALF_UP)
    arrow = "↑" if moved > 0 else "↓" if moved < 0 else "→"
    css = ""
    if moved:
        good = (moved < 0) == (key in WORSE_WHEN_UP)
        css = "ok-text" if good else "danger-text"
    return {"text": f"{arrow} {abs(moved)}% vs {label}", "css": css}


def business_analytics(today, period):
    first, last = period_bounds(today, period)
    window = Window(first, last, today)
    previous = Window(*previous_bounds(today, period, first), today)
    money = period_money(first, last)
    machines = fleet_machines()
    booked = booked_hours(window)
    rows = machine_rows(window, money["lines"], booked, machines)

    people, asked = reach(window), demand(window)
    current = headline(window, money, booked, machines, people, asked)
    before = headline(
        previous, period_money(previous.first, previous.last), booked_hours(previous), machines,
        reach(previous), demand(previous),
    )
    label = PREVIOUS_LABELS[period]
    return {
        "elapsed_days": window.days,
        "fleet_utilisation": current["utilisation"],
        "machine_rows": rows,
        "type_rows": type_earnings(money["lines"]),
        "reach": people,
        "demand": {**asked, "queue": queue_length()},
        "dues": dues(today, window, money),
        "changes": {key: change(key, value, before[key], label) for key, value in current.items()},
    }
