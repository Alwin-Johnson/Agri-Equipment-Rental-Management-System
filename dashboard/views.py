from collections import defaultdict
from datetime import datetime, time, timedelta
from decimal import Decimal

from django.contrib.auth.decorators import login_required
from django.db.backends.postgresql.psycopg_any import DateTimeTZRange
from django.db.models import DateTimeField, Func
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone

from billing.models import Bill
from bookings.models import Assignment
from core.models import District, Farmer, Machine, MachineType, Operator, Village
from dashboard.templatetags.ks import inr
from operations.models import Breakdown, ToolCheckout


def setup_steps(has_machines):
    has_operators = Operator.objects.exists()
    has_farmers = Farmer.objects.exists()
    if has_machines and has_operators and has_farmers:
        return []

    has_districts = District.objects.exists()
    has_machine_types = MachineType.objects.exists()
    return [
        (Village.objects.exists(), "Add your districts and villages",
         "Add a village" if has_districts else "Add a district",
         reverse("admin:core_village_add" if has_districts else "admin:core_district_add")),
        (has_machines, "Add your machines and their rates",
         "Add a machine" if has_machine_types else "Add a machine type",
         reverse("admin:core_machine_add" if has_machine_types else "admin:core_machinetype_add")),
        (has_operators, "Add your operators", "Add an operator", reverse("admin:core_operator_add")),
        (has_farmers, "Add the farmers you work with", "Add a farmer", reverse("admin:core_farmer_add")),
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
        "overdue_url": reverse("admin:billing_bill_changelist", query={
            "status__in": ",".join(statuses),
            "due_date__lt": today.isoformat(),
        }),
    }


def machine_rows_and_alerts(machines):
    rows, urgent, soon = [], [], []
    attention_ids = set()

    for machine in machines:
        if machine.status == Machine.Status.RETIRED:
            continue
        remaining = machine.service_due_in_hours
        interval = machine.machine_type.service_interval_hours
        used_pct = max(0, min(100, (interval - remaining) * 100 / interval)) if interval else 100
        if machine.status == Machine.Status.BROKEN:
            status, status_class = "Broken", "bg-brick text-white"
        elif machine.status == Machine.Status.IN_SERVICE:
            status, status_class = "In service", "bg-monsoon text-white"
        elif machine.is_service_overdue:
            status, status_class = "Service overdue", "bg-brick text-white"
        elif remaining <= 20:
            status, status_class = "Service soon", "bg-haldi/20 text-soil"
        else:
            status, status_class = "Ready", "bg-leaf-light text-leaf"

        rows.append({
            "status": status, "status_class": status_class,
            "machine": machine, "remaining": remaining, "hours": abs(remaining), "used_pct": used_pct,
        })

        if machine.status == Machine.Status.BROKEN:
            urgent.append((
                f"{machine} is broken.", "Open machine",
                reverse("admin:core_machine_change", args=[machine.pk]),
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
                reverse("admin:operations_servicelog_add", query={"machine": machine.pk}),
            ))
            attention_ids.add(machine.pk)

    return rows, urgent, soon, attention_ids


@login_required
def home(request):
    local_tz = timezone.get_default_timezone()
    opened_at = timezone.localtime(timezone.now(), local_tz)
    today = opened_at.date()
    start = datetime.combine(today, time.min, tzinfo=local_tz)
    end = datetime.combine(today + timedelta(days=1), time.min, tzinfo=local_tz)
    assignments = list(Assignment.objects.filter(
        is_active=True, slot__overlap=DateTimeTZRange(start, end),
    ).select_related("booking__farmer", "booking__village", "machine", "operator").order_by(
        Func("slot", function="lower", output_field=DateTimeField()).asc(nulls_first=True), "pk",
    ))

    machines = list(Machine.objects.select_related("machine_type"))
    rows, urgent, soon, attention_ids = machine_rows_and_alerts(machines)
    for breakdown in Breakdown.objects.filter(resolved_at__isnull=True).select_related("machine"):
        urgent.append((
            f"{breakdown.machine} has a breakdown that still needs fixing.", "Open breakdown",
            reverse("admin:operations_breakdown_change", args=[breakdown.pk]),
        ))
        attention_ids.add(breakdown.machine_id)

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
            reverse("admin:operations_toolcheckout_change", args=[checkout.pk]),
        ))

    return render(request, "dashboard/home.html", {
        "opened_at": opened_at,
        "setup_steps": setup_steps(bool(rows)),
        "assignments": assignments,
        "machine_rows": rows,
        "machines_needing_attention": len(attention_ids),
        "all_machines_ready": all(row["machine"].status == Machine.Status.AVAILABLE for row in rows),
        "attention_groups": (("Overdue or broken", "brick", urgent), ("Due soon", "haldi", soon)),
        "has_alerts": bool(urgent or soon),
        "money": money,
    })
