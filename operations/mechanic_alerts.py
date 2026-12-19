"""Breakdown alerts to linked mechanics on Telegram, and their one-tap acknowledgement.

The alert is sent after the breakdown commits (see ``operations.services.report_breakdown``).
Every send is logged in NotificationLog with the template key ``breakdown_mechanic:<breakdown>:<mechanic>``,
so a retry never alerts the same mechanic twice for the same breakdown.
"""

import logging
from dataclasses import dataclass

from django.db import transaction
from django.db.backends.postgresql.psycopg_any import DateTimeTZRange
from django.utils import timezone

from bookings.models import Assignment, Booking
from core.models import Mechanic
from notifications.models import NotificationLog
from notifications.service import notify_mechanic

from .models import Breakdown, Job

logger = logging.getLogger(__name__)

ACK_CALLBACK_PREFIX = "brk:ack:"
ACK_BUTTON_TEXT = "🔧 On my way"


def alert_template_key(breakdown_id: int, mechanic_id: int) -> str:
    return f"breakdown_mechanic:{breakdown_id}:{mechanic_id}"


def active_mechanics_with_chat():
    return Mechanic.objects.filter(is_active=True, telegram_chat_id__isnull=False).order_by("pk")


def _location(breakdown: Breakdown) -> str:
    job = (
        Job.objects.filter(
            assignment__machine=breakdown.machine, assignment__is_active=True,
            started_at__isnull=False, ended_at__isnull=True,
        )
        .select_related("assignment__booking__village")
        .order_by("-started_at", "-pk")
        .first()
    )
    if job is not None and job.assignment.booking.village_id:
        return str(job.assignment.booking.village)
    if breakdown.machine.base_village_id:
        return f"{breakdown.machine.base_village} (base village)"
    return "not known"


def _waiting_bookings(breakdown: Breakdown) -> int:
    return (
        Assignment.objects.filter(
            machine=breakdown.machine, is_active=True,
            booking__status=Booking.Status.SCHEDULED,
            slot__overlap=DateTimeTZRange(timezone.now(), None),
        )
        .values("booking_id").distinct().count()
    )


def _service_line(machine) -> str:
    due = machine.service_due_in_hours
    if due <= 0:
        status = f"service overdue by {abs(due):.1f} h"
    else:
        status = f"service due in {due:.1f} h"
    return f"Engine hours: {machine.engine_hours:.1f}; {status}"


def mechanic_alert_text(breakdown: Breakdown) -> str:
    """The alert body. Plain text: it is sent without a parse mode, so names are never interpreted."""
    machine = breakdown.machine
    reporter = breakdown.reported_by
    if reporter is not None:
        reporter_line = f"Reported by: {reporter.name} ({reporter.phone})"
    else:
        reporter_line = "Reported by: unknown"
    title = f"{machine.name}" + (f" ({machine.registration_no})" if machine.registration_no else "")
    lines = [
        f"🔧 Breakdown #{breakdown.pk}: {title}",
        "मशीन खराब हो गई है / Machine has broken down",
        "",
        f"Where: {_location(breakdown)}",
        f"Problem: {breakdown.description}",
        reporter_line,
        f"Waiting or affected bookings: {_waiting_bookings(breakdown)}",
        _service_line(machine),
    ]
    if breakdown.acknowledged_by_id:
        when = timezone.localtime(breakdown.acknowledged_at).strftime("%H:%M")
        lines += ["", f"Acknowledged by {breakdown.acknowledged_by.name} at {when}"]
    return "\n".join(lines)


def _ack_markup(breakdown_id: int) -> dict:
    return {"inline_keyboard": [[{"text": ACK_BUTTON_TEXT, "callback_data": f"{ACK_CALLBACK_PREFIX}{breakdown_id}"}]]}


def alert_mechanics(breakdown_id: int) -> None:
    """Send the alert to every active linked mechanic who has not had it yet. Never raises."""
    try:
        breakdown = Breakdown.objects.select_related(
            "machine__machine_type", "machine__base_village", "reported_by", "acknowledged_by",
        ).get(pk=breakdown_id)
        text = mechanic_alert_text(breakdown)
        for mechanic in active_mechanics_with_chat():
            key = alert_template_key(breakdown.pk, mechanic.pk)
            if NotificationLog.objects.filter(template_key=key).exists():
                continue
            notify_mechanic(
                mechanic=mechanic, template_key=key, text=text,
                reply_markup=None if breakdown.acknowledged_by_id else _ack_markup(breakdown.pk),
            )
    except Exception:
        # The breakdown is already saved. A failed alert must never undo or hide the report.
        logger.exception("Could not send breakdown alerts for breakdown %s", breakdown_id)


@dataclass(frozen=True)
class AckResult:
    outcome: str  # acknowledged | already_yours | taken | closed | not_mechanic | missing
    breakdown: Breakdown | None = None
    mechanic: Mechanic | None = None  # the mechanic who acknowledged (for taken and already_yours)


def acknowledge_breakdown(breakdown_id: int, chat_id: int) -> AckResult:
    """Record the first On my way tap. Only an active linked mechanic's chat may acknowledge."""
    with transaction.atomic():
        mechanic = Mechanic.objects.filter(telegram_chat_id=chat_id, is_active=True).first()
        if mechanic is None:
            return AckResult("not_mechanic")
        breakdown = (
            Breakdown.objects.select_for_update(of=("self",))
            .select_related("machine__machine_type", "machine__base_village", "reported_by", "acknowledged_by")
            .filter(pk=breakdown_id)
            .first()
        )
        if breakdown is None:
            return AckResult("missing")
        if breakdown.acknowledged_by_id:
            outcome = "already_yours" if breakdown.acknowledged_by_id == mechanic.pk else "taken"
            return AckResult(outcome, breakdown, breakdown.acknowledged_by)
        if breakdown.resolved_at is not None:
            return AckResult("closed", breakdown)
        breakdown.acknowledged_by = mechanic
        breakdown.acknowledged_at = timezone.now()
        breakdown.save(update_fields=["acknowledged_by", "acknowledged_at"])
        return AckResult("acknowledged", breakdown, mechanic)
