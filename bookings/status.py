"""Booking status transition rules."""

from django.db import transaction
from django.utils import timezone

from .models import Booking

ALLOWED = {
    Booking.Status.REQUESTED: {
        Booking.Status.QUEUED,
        Booking.Status.SCHEDULED,
        Booking.Status.CANCELLED,
    },
    Booking.Status.QUEUED: {
        Booking.Status.SCHEDULED,
        Booking.Status.CANCELLED,
    },
    Booking.Status.SCHEDULED: {
        Booking.Status.IN_PROGRESS,
        Booking.Status.QUEUED,
        Booking.Status.CANCELLED,
    },
    Booking.Status.IN_PROGRESS: {
        Booking.Status.COMPLETED,
    },
    Booking.Status.COMPLETED: set(),
    Booking.Status.CANCELLED: set(),
}

_CURRENT_LABEL = {
    Booking.Status.REQUESTED: "A requested",
    Booking.Status.QUEUED: "A queued",
    Booking.Status.SCHEDULED: "A scheduled",
    Booking.Status.IN_PROGRESS: "An in-progress",
    Booking.Status.COMPLETED: "A completed",
    Booking.Status.CANCELLED: "A cancelled",
}

_TARGET_ACTION = {
    Booking.Status.REQUESTED: "moved back to requested",
    Booking.Status.QUEUED: "moved to the queue",
    Booking.Status.SCHEDULED: "scheduled",
    Booking.Status.IN_PROGRESS: "started",
    Booking.Status.COMPLETED: "completed",
    Booking.Status.CANCELLED: "cancelled",
}


class InvalidTransition(ValueError):
    """Raised when a booking status change is not allowed."""


def transition_error(current, new) -> str:
    """Return a plain-English error message for a disallowed status transition."""
    subject = _CURRENT_LABEL.get(current, f"A {str(current).lower()}")
    action = _TARGET_ACTION.get(new, f"changed to {str(new).lower()}")
    return f"{subject} booking can't be {action}."


def allowed_next(booking) -> set:
    """Return the set of statuses that ``booking`` may move to next."""
    status = booking.status if hasattr(booking, "status") else booking
    return set(ALLOWED.get(status, ()))


def can_transition(booking, new) -> bool:
    """Return True if ``booking`` is allowed to move to ``new``."""
    return new in allowed_next(booking)


def transition(booking, new, *, save=True):
    """Move ``booking`` to ``new`` if allowed, or raise ``InvalidTransition``."""
    if not save:
        if not can_transition(booking, new):
            raise InvalidTransition(transition_error(booking.status, new))
        booking.status = new
        return booking

    if booking.pk is None:
        raise InvalidTransition("Save the booking before changing its status.")

    with transaction.atomic():
        locked = Booking.objects.select_for_update().get(pk=booking.pk)
        if not can_transition(locked, new):
            raise InvalidTransition(transition_error(locked.status, new))
        locked.status = new
        locked.updated_at = timezone.now()
        locked.save(update_fields=["status", "updated_at"])
        booking.status = locked.status
        booking.updated_at = locked.updated_at
    return booking
