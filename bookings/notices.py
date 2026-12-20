"""Farmer messages for changes that staff make to bookings. Each one is sent after the transaction commits."""

from functools import partial

from django.db import transaction
from django.utils import timezone

from notifications.farmer_updates import booking_edited, booking_queued, booking_received
from notifications.messages import booking_changed
from notifications.service import notify

from .models import Assignment, Booking
from .queue import queue_position

OPEN_NOTICE_STATUSES = (
    Booking.Status.REQUESTED, Booking.Status.QUEUED, Booking.Status.SCHEDULED, Booking.Status.IN_PROGRESS,
)


def booking_snapshot(booking):
    """The fields a staff edit can change, read before the form touches the instance."""
    return {
        "machine": booking.machine_type_id,
        "village": booking.village_id,
        "area": booking.area_acres,
        "dates": (booking.preferred_from, booking.preferred_to),
    }


def changed_fields(before, booking):
    after = booking_snapshot(booking)
    return [name for name in ("machine", "village", "area", "dates") if before[name] != after[name]]


def stamp_key(prefix, pk, when=None):
    when = when or timezone.now()
    return f"{prefix}:{pk}:{when:%Y%m%d%H%M%S%f}"


def _send_after_commit(farmer, key, text):
    transaction.on_commit(partial(notify, farmer=farmer, template_key=key, text=text))


def notify_booking_saved(booking, before, when=None):
    """Staff created (``before`` is None) or edited a booking. An edit that changed nothing sends nothing."""
    if before is None:
        _send_after_commit(
            booking.farmer, f"booking_received:{booking.pk}",
            booking_received(booking, queue_position(booking)),
        )
        return
    if booking.status not in OPEN_NOTICE_STATUSES:
        return
    changed = changed_fields(before, booking)
    if not changed:
        return
    _send_after_commit(
        booking.farmer, stamp_key("booking_edited", booking.pk, when),
        booking_edited(booking, changed),
    )


def previous_assignment(booking, assignment):
    """The assignment this one replaced: the most recent inactive assignment of the booking before it."""
    return (
        Assignment.objects.filter(booking=booking, is_active=False, pk__lt=assignment.pk)
        .select_related("machine", "operator").order_by("-pk").first()
    )


def scheduled_replacement_text(booking, assignment):
    return booking_changed(booking, assignment, previous_assignment(booking, assignment))


def notify_back_in_queue(booking, when=None):
    """Staff moved a booking back to the queue. Called after the transition to QUEUED."""
    _send_after_commit(
        booking.farmer, stamp_key("booking_queued", booking.pk, when),
        booking_queued(booking, queue_position(booking)),
    )
