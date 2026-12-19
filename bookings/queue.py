from django.db.models import Q

from .models import Booking


OPEN_STATUSES = tuple(status for status in Booking.Status if status not in (Booking.Status.COMPLETED, Booking.Status.CANCELLED))


def unassigned_bookings(machine_type_id):
    return Booking.objects.filter(machine_type_id=machine_type_id, status__in=OPEN_STATUSES).exclude(assignments__is_active=True)


def queue_position(booking):
    if booking.status not in OPEN_STATUSES:
        return None
    return 1 + unassigned_bookings(booking.machine_type_id).filter(
        Q(created_at__lt=booking.created_at) | Q(created_at=booking.created_at, pk__lt=booking.pk),
    ).count()
