from collections import Counter
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Exists, OuterRef, Value
from django.db.models.functions import Concat
from django.utils import timezone

from billing.models import Bill
from billing.queries import UNPAID, in_dispute, with_balances
from bookings.models import Assignment
from bookings.scheduling import day_window
from core.models import Machine
from operations.models import ToolCheckout
from operations.tool_services import overdue_checkouts
from .messages import bill_reminder, job_tomorrow, tool_overdue
from .models import NotificationLog
from .service import notify

TOOL_REMINDER_PERIOD = timedelta(days=max(1, settings.TOOL_REMINDER_PERIOD_DAYS))
SERVICE_REMINDER_PERIOD = timedelta(days=max(1, settings.SERVICE_REMINDER_PERIOD_DAYS))


def service_due_machines():
    """Machines needing staff follow-up, using the shared maintenance calculation."""
    now = timezone.now()
    machines = Machine.objects.filter(status=Machine.Status.AVAILABLE).select_related("machine_type")
    return [machine for machine in machines if machine.service_due_in_hours <= 20 and not NotificationLog.objects.filter(
        template_key=f"service_due:{machine.pk}:{machine.last_service_engine_hours}",
        created_at__gte=now - SERVICE_REMINDER_PERIOD,
    ).exists()]


def due_reminders():
    now = timezone.now()
    today = timezone.localdate(now, timezone.get_default_timezone())
    start, end = day_window(today + timedelta(days=1), working=False)
    recent_attempts = NotificationLog.objects.filter(
        farmer_id=OuterRef("farmer_id"), created_at__gte=now - timedelta(days=3),
    )
    manual_handoffs = recent_attempts.filter(
        channel=NotificationLog.Channel.WHATSAPP, template_key="bill_reminder",
        text__contains=Concat(Value("बिल "), OuterRef("number"), Value(" के ₹")),
    )
    bills = with_balances(Bill.objects.all()).filter(
        due_date__lte=today + timedelta(days=2), status__in=UNPAID, outstanding__gt=0,
    ).filter(
        ~Exists(recent_attempts.filter(template_key=Concat(Value("bill_reminder:"), OuterRef("pk")))),
        ~Exists(manual_handoffs),
        ~in_dispute(),  # don't chase a farmer for a bill he has disputed
    ).select_related("farmer").order_by("due_date", "pk")
    job_logs = NotificationLog.objects.filter(
        farmer_id=OuterRef("booking__farmer_id"),
        template_key=Concat(Value("job_tomorrow:"), OuterRef("pk")),
    )
    jobs = Assignment.objects.filter(
        is_active=True, slot__startswith__gte=start, slot__startswith__lt=end,
    ).filter(~Exists(job_logs)).select_related("booking__farmer", "booking__village", "machine", "operator")
    tool_logs = NotificationLog.objects.filter(
        farmer_id=OuterRef("farmer_id"),
        template_key=Concat(Value("tool_overdue:"), OuterRef("pk")),
        created_at__gte=now - TOOL_REMINDER_PERIOD,
    )
    tools = overdue_checkouts().filter(~Exists(tool_logs))
    return bills, jobs, tools


def due_reminder_count():
    return sum(queryset.count() for queryset in due_reminders()) + len(service_due_machines())


def _send_due(queryset, pk, key, build_message):
    with transaction.atomic():
        # Lock first, then check eligibility again with a fresh statement so
        # concurrent command and Money runs see each other's committed logs.
        if queryset.model.objects.select_for_update().filter(pk=pk).first() is None:
            return None
        item = queryset.filter(pk=pk).first()
        if item is None:
            return None
        farmer, text = build_message(item)
        return notify(farmer=farmer, template_key=f"{key}:{pk}", text=text)


def send_overdue_tool_reminder(checkout_id):
    """Use the same eligibility and delivery path for an operator's reminder."""
    with transaction.atomic():
        checkout = ToolCheckout.objects.select_for_update().filter(pk=checkout_id).first()
        if checkout is None or checkout.returned_at is not None or checkout.due_back >= timezone.localdate():
            return "invalid"
        key = f"tool_overdue:{checkout_id}"
        if NotificationLog.objects.filter(
            farmer_id=checkout.farmer_id, template_key=key,
            created_at__gte=timezone.now() - TOOL_REMINDER_PERIOD,
        ).exists():
            return "recent"
        checkout = ToolCheckout.objects.select_related("tool", "farmer").get(pk=checkout_id)
        return notify(
            farmer=checkout.farmer, template_key=key,
            text=tool_overdue(checkout, timezone.localdate()),
        ).status


def run_due_reminders(*, dry_run=False, report=None):
    bills, jobs, tools = due_reminders()
    batches = (
        (bills, "bill_reminder", lambda bill: (bill.farmer, bill_reminder(bill, bill.outstanding, settings.UPI_VPA))),
        (jobs, "job_tomorrow", lambda assignment: (assignment.booking.farmer, job_tomorrow(assignment))),
        (tools, "tool_overdue", lambda checkout: (checkout.farmer, tool_overdue(checkout, timezone.localdate()))),
    )
    counts = Counter()
    for queryset, key, build_message in batches:
        for pk in list(queryset.values_list("pk", flat=True)):
            if dry_run:
                counts["planned"] += 1
                if report:
                    report(f"Would send {key}:{pk}")
                continue
            log = _send_due(queryset, pk, key, build_message)
            if log:
                counts[log.status] += 1
                if report:
                    status_label = {
                        NotificationLog.Status.SENT: "sent",
                        NotificationLog.Status.NO_CHANNEL: "not reachable",
                        NotificationLog.Status.FAILED: "failed",
                    }[log.status]
                    report(f"{log.template_key} for {log.farmer} on {log.get_channel_display()} — {status_label}")
    for machine in service_due_machines():
        key = f"service_due:{machine.pk}:{machine.last_service_engine_hours}"
        if dry_run:
            counts["planned"] += 1
            if report:
                report(f"Would flag {key}")
            continue
        with transaction.atomic():
            locked = Machine.objects.select_for_update().select_related("machine_type").get(pk=machine.pk)
            if locked.status != Machine.Status.AVAILABLE or locked.service_due_in_hours > 20:
                continue
            key = f"service_due:{locked.pk}:{locked.last_service_engine_hours}"
            if NotificationLog.objects.filter(template_key=key, created_at__gte=timezone.now() - SERVICE_REMINDER_PERIOD).exists():
                continue
            NotificationLog.objects.create(
                channel=NotificationLog.Channel.TELEGRAM, template_key=key,
                text=f"Service due: {locked.name} ({locked.registration_no or locked.pk}), "
                     f"{locked.engine_hours} engine hours, {locked.service_due_in_hours} hours remaining.",
                status=NotificationLog.Status.NO_CHANNEL,
                error="Staff notification recipient is not configured; office follow-up required",
            )
            counts[NotificationLog.Status.NO_CHANNEL] += 1
            if report:
                report(f"Flagged {key} for staff follow-up")
    if dry_run:
        return f"Would send {counts['planned']} reminders."
    status = NotificationLog.Status
    return f"Sent {counts[status.SENT]}, not reachable {counts[status.NO_CHANNEL]}, failed {counts[status.FAILED]}"
