from collections import defaultdict
from datetime import datetime, time, timedelta
from decimal import Decimal

from django.db.backends.postgresql.psycopg_any import DateTimeTZRange
from django.db.models import DateTimeField, F, Func
from django.http import JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_safe

from billing.models import Bill
from billing.queries import in_dispute
from bookings.missed_calls import attach_start_urls, open_missed_calls
from bookings.models import Assignment, Booking
from bookings.public_queue import schedule_map_points
from core.machine_status import machine_row
from core.models import Farmer, Machine, Operator, Village
from core.roles import is_admin, owner_required, staff_required
from operations.diesel_check import flagged_machines, plain
from dashboard.templatetags.ks import inr
from operations.models import Breakdown, SparePart, ToolCheckout
from operations.tool_services import overdue_checkouts

from .analytics import business_analytics
from .business import PERIODS, business_report
from .business_actions import claim_steps, payment_form
from .landing import farmer_landing


def setup_steps(has_machines):
    has_operators = Operator.objects.exists()
    has_farmers = Farmer.objects.exists()
    if has_machines and has_operators and has_farmers:
        return []

    return [
        (Village.objects.exists(), "Add your districts and villages",
         "All records",
         reverse("admin:index")),
        (has_machines, "Add your machines and their rates",
         "Add a machine",
         reverse("core:machine-new")),
        (has_operators, "Add your operators", "All records", reverse("admin:index")),
        (has_farmers, "Add the farmers you work with", "Add a farmer", reverse("core:farmer-new")),
    ]


def money_to_collect(today):
    statuses = [status for status in Bill.Status if status not in (Bill.Status.PAID, Bill.Status.CANCELLED)]
    bills = Bill.objects.filter(status__in=statuses).select_related("farmer__village").prefetch_related(
        "lines", "payments",
    )

    total = overdue = Decimal(0)
    farmers, overdue_farmers = set(), set()
    villages = defaultdict(Decimal)
    for bill in bills:
        balance = sum(line.amount for line in bill.lines.all()) - sum(payment.amount for payment in bill.payments.all())
        if balance <= 0:
            continue
        total += balance
        farmers.add(bill.farmer_id)
        villages[bill.farmer.village] += balance
        if bill.due_date < today:
            overdue += balance
            overdue_farmers.add(bill.farmer_id)

    return {
        "total": total,
        "overdue": overdue,
        "farmer_count": len(farmers),
        "overdue_farmer_count": len(overdue_farmers),
        "villages": sorted(villages.items(), key=lambda row: (-row[1], row[0].name, row[0].pk))[:5],
        "overdue_url": reverse("billing:list", query={"overdue": "on"}),
    }


def diesel_alert(check):
    """One line for Needs attention, in the words the office uses."""
    name = check.machine
    if check.no_work:
        return f"Diesel filled but no work recorded: {name} — {plain(check.litres)} L in the last 7 days."
    return (
        f"Possible diesel loss: {name} — {plain(check.litres)} L filled, {check.hours.quantize(Decimal('0.1'))} h worked, "
        f"expected ≤ {plain(check.allowed)} L; {plain(check.excess)} L ({inr(check.excess_cost)}) unexplained (last 7 days)."
    )


def machine_rows_and_alerts(machines):
    rows, urgent, soon = [], [], []
    attention_ids = set()

    for machine in machines:
        if machine.status == Machine.Status.RETIRED:
            continue
        remaining = machine.service_due_in_hours
        rows.append(machine_row(machine))

        if machine.status == Machine.Status.BROKEN:
            urgent.append((
                f"{machine} is broken.", "Open machine",
                reverse("core:machine-detail", args=[machine.pk]),
            ))
            attention_ids.add(machine.pk)
        if remaining <= 20:
            hours = abs(remaining)
            amount = format(hours, ".2f").rstrip("0").rstrip(".")
            duration = f"{amount} hour" if hours == 1 else f"{amount} hours"
            if machine.is_service_overdue:
                message = f"{machine} is {duration} past its service." if remaining else f"{machine} needs a service now."
                alerts = urgent
            else:
                message = f"{machine} needs a service in {duration}."
                alerts = soon
            alerts.append((
                message, "Record service",
                reverse("core:machine-detail", args=[machine.pk], fragment="service"),
            ))
            attention_ids.add(machine.pk)

    return rows, urgent, soon, attention_ids


def home(request):
    """Today for office staff; the farmer landing page for anonymous visitors."""
    if not request.user.is_authenticated:
        return farmer_landing(request)
    return office_home(request)


# Signed-in users keep the login redirect they had before the landing page existed.
home.role_check = is_admin


@staff_required
def office_home(request):
    local_tz = timezone.get_default_timezone()
    opened_at = timezone.localtime(timezone.now(), local_tz)
    today = opened_at.date()
    start = datetime.combine(today, time.min, tzinfo=local_tz)
    end = datetime.combine(today + timedelta(days=1), time.min, tzinfo=local_tz)
    assignments = list(Assignment.objects.filter(
        is_active=True, slot__overlap=DateTimeTZRange(start, end),
    ).select_related("booking__farmer", "booking__village", "booking__machine_type", "machine", "operator").order_by(
        Func("slot", function="lower", output_field=DateTimeField()).asc(nulls_first=True), "pk",
    ))

    machines = list(Machine.objects.select_related("machine_type"))
    rows, urgent, soon, attention_ids = machine_rows_and_alerts(machines)
    for breakdown in Breakdown.objects.filter(resolved_at__isnull=True).select_related("machine", "acknowledged_by"):
        urgent.append((
            f"{breakdown.machine} has a breakdown that still needs fixing. {breakdown.mechanic_status_label()}.",
            "Open breakdown",
            reverse("core:machine-detail", args=[breakdown.machine_id], fragment="breakdowns"),
        ))
        attention_ids.add(breakdown.machine_id)

    for check in flagged_machines(window_days=7):
        urgent.append((
            diesel_alert(check), "Open machine",
            reverse("core:machine-detail", args=[check.machine.pk], fragment="diesel"),
        ))
        attention_ids.add(check.machine.pk)

    for bill in Bill.objects.filter(in_dispute()).select_related("farmer").order_by("issued_on", "pk"):
        urgent.append((
            f"{bill.farmer} disputed bill {bill.number}.", "Resolve", reverse("billing:detail", args=[bill.pk]),
        ))

    missed = list(open_missed_calls())
    attach_start_urls(missed)

    low_spares = list(SparePart.objects.filter(stock_qty__lt=F("min_qty")).order_by("name", "pk"))
    if low_spares:
        names = ", ".join(part.name for part in low_spares)
        soon.append((
            f"{len(low_spares)} spare part{'s' if len(low_spares) != 1 else ''} running low: {names}.",
            "Open spares", reverse("operations:spares"),
        ))

    money = money_to_collect(today)
    if count := money["overdue_farmer_count"]:
        people = "farmer" if count == 1 else "farmers"
        urgent.append((f"{inr(money['overdue'])} overdue from {count} {people}.", "See bills", money["overdue_url"]))

    late_checkouts = ToolCheckout.objects.filter(returned_at__isnull=True, due_back__lt=today).select_related(
        "tool", "farmer",
    )
    for checkout in late_checkouts:
        days = (today - checkout.due_back).days
        duration = f"{days} day" if days == 1 else f"{days} days"
        urgent.append((
            f"{checkout.tool} is {duration} late with {checkout.farmer}.", "Open",
            reverse("core:farmer-detail", args=[checkout.farmer_id], fragment="tools"),
        ))

    return render(request, "dashboard/home.html", {
        "opened_at": opened_at,
        "setup_steps": setup_steps(bool(rows)),
        "assignments": assignments,
        "machine_rows": rows,
        "machines_needing_attention": len(attention_ids),
        "all_machines_ready": all(row["machine"].status == Machine.Status.AVAILABLE for row in rows),
        "service_rows": sorted(rows, key=lambda row: row["remaining"])[:5],
        "alerts": [(*alert, "danger") for alert in urgent] + [(*alert, "warn") for alert in soon],
        "money": money,
        "map_points": schedule_map_points(),
        "missed_calls": missed,
    })


@owner_required
@require_safe
def attention_center(request):
    """Current actionable issues for the owner, using the same queries as Today."""
    today = timezone.localdate()
    now = timezone.now()
    machine_rows, _, _, _ = machine_rows_and_alerts(
        Machine.objects.select_related("machine_type").order_by("name", "pk")
    )
    overdue_service = [
        {"machine_id": row["machine"].pk, "machine": str(row["machine"]),
         "hours_overdue": str(-row["remaining"]),
         "url": reverse("core:machine-detail", args=[row["machine"].pk], fragment="service")}
        for row in machine_rows if row["machine"].is_service_overdue
    ]
    broken = [
        {"machine_id": row["machine"].pk, "machine": str(row["machine"]),
         "url": reverse("core:machine-detail", args=[row["machine"].pk], fragment="breakdowns")}
        for row in machine_rows if row["machine"].status == Machine.Status.BROKEN
    ]
    delayed_waiting = Booking.objects.filter(
        status__in=(Booking.Status.REQUESTED, Booking.Status.QUEUED), preferred_to__lt=today,
    ).exclude(assignments__is_active=True).select_related("machine_type").order_by("preferred_to", "pk")
    delayed = [
        {"booking_id": booking.pk, "machine_type": booking.machine_type.name,
         "requested_by": booking.preferred_to.isoformat(), "reason": "Requested dates passed without an assignment",
         "url": reverse("bookings:detail", args=[booking.pk])}
        for booking in delayed_waiting
    ]
    expired_assignments = Assignment.objects.filter(
        is_active=True, booking__status=Booking.Status.SCHEDULED, slot__endswith__lt=now,
        job__isnull=True,
    ).select_related("booking__machine_type").order_by("slot", "pk")
    delayed.extend(
        {"booking_id": assignment.booking_id, "machine_type": assignment.booking.machine_type.name,
         "requested_by": assignment.slot.upper.isoformat(), "reason": "Scheduled job has not started",
         "url": reverse("bookings:detail", args=[assignment.booking_id])}
        for assignment in expired_assignments
    )
    tools = [
        {"checkout_id": checkout.pk, "tool": str(checkout.tool), "due_back": checkout.due_back.isoformat(),
         "url": reverse("core:farmer-detail", args=[checkout.farmer_id], fragment="tools")}
        for checkout in overdue_checkouts()
    ]
    disputes = [
        {"bill_id": bill.pk, "number": bill.number, "url": reverse("billing:detail", args=[bill.pk])}
        for bill in Bill.objects.filter(in_dispute()).order_by("issued_on", "pk")
    ]
    money = money_to_collect(today)
    categories = {
        "overdue_maintenance": {"count": len(overdue_service), "items": overdue_service},
        "broken_machines": {"count": len(broken), "items": broken},
        "delayed_bookings": {"count": len(delayed), "items": delayed},
        "overdue_tools": {"count": len(tools), "items": tools},
        "outstanding_payments": {"amount": str(money["total"]), "farmer_count": money["farmer_count"],
                                 "overdue_amount": str(money["overdue"]), "url": reverse("billing:list")},
        "unresolved_disputes": {"count": len(disputes), "items": disputes},
    }
    return JsonResponse({"generated_at": now.isoformat(), "categories": categories})


BUSINESS_TABS = {
    "overview": "Overview", "machines": "Machines", "dues": "Dues", "demand": "Demand",
    "pay": "Operator pay", "loans": "Loans and subsidy",
}


@owner_required
@require_safe
def business(request):
    period = request.GET.get("period", "week")
    if period not in PERIODS:
        period = "week"
    tab = request.GET.get("tab")
    if tab not in BUSINESS_TABS:
        tab = "overview"
    today = timezone.localdate()
    report = business_report(today, period)
    for row in report["loans"]:
        row["form"] = payment_form(row["loan"])
    report["claims"] = [(claim, claim_steps(claim)) for claim in report["claims"]]
    return render(request, "dashboard/business.html", {
        **report,
        **business_analytics(today, period),
        "tab": tab, "tabs": BUSINESS_TABS.items(),
        "period": period,
        "periods": PERIODS.items(),
        "period_label": PERIODS[period],
    })
