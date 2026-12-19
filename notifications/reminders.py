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
from .messages import bill_reminder, job_tomorrow
from .models import NotificationLog
from .service import notify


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
    return bills, jobs


def due_reminder_count():
    return sum(queryset.count() for queryset in due_reminders())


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


def run_due_reminders(*, dry_run=False, report=None):
    bills, jobs = due_reminders()
    batches = (
        (bills, "bill_reminder", lambda bill: (bill.farmer, bill_reminder(bill, bill.outstanding, settings.UPI_VPA))),
        (jobs, "job_tomorrow", lambda assignment: (assignment.booking.farmer, job_tomorrow(assignment))),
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
    if dry_run:
        return f"Would send {counts['planned']} reminders."
    status = NotificationLog.Status
    return f"Sent {counts[status.SENT]}, not reachable {counts[status.NO_CHANNEL]}, failed {counts[status.FAILED]}"
