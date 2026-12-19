"""Follow-up offers after a job: for example a straw reaper after a combine harvest (stubble burning is the alternative).

The follow-up type is data: ``MachineType.follow_up_type``. The offer belongs to the job's own farmer and can be
taken once per completed booking (``Booking.follow_up_of`` with a unique constraint).
"""

from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction

from operations.models import Job
from .estimates import estimate_price
from .models import Booking
from .services import booking_today, create_booking_from_bot

FOLLOW_UP_CROP = "Straw management after combine harvest"
WINDOW_DAYS = 7


@dataclass(frozen=True)
class FollowUpOffer:
    job: Job
    booking: Booking
    machine_type: object
    acres: Decimal
    preferred_from: object
    preferred_to: object
    estimate: dict | None

    @property
    def is_stubble(self):
        """True for a straw reaper: the offer then talks about not burning the stubble."""
        return is_stubble_type(self.machine_type)


def is_stubble_type(machine_type):
    return "straw" in f"{machine_type.name} {machine_type.code}".lower()


def job_acres(job):
    return job.acres_covered if job.acres_covered else job.assignment.booking.area_acres


def offer_for_job(job):
    """The follow-up offer for a finished ``job``, or None when its machine type has none or it is already booked."""
    booking = job.assignment.booking
    follow_up = booking.machine_type.follow_up_type
    if follow_up is None or job.ended_at is None or booking.follow_up_bookings.exists():
        return None
    acres = Decimal(job_acres(job))
    start = booking_today() + timedelta(days=1)
    end = start + timedelta(days=WINDOW_DAYS - 1)
    return FollowUpOffer(
        job=job, booking=booking, machine_type=follow_up, acres=acres, preferred_from=start, preferred_to=end,
        estimate=estimate_price(follow_up, acres, start, end),
    )


def get_offer(job_id, farmer_id):
    """``(outcome, offer)``. Outcome is "ok", "not_owner", "not_offered" or "already"."""
    job = (
        Job.objects.select_related("assignment__booking__machine_type__follow_up_type", "assignment__booking__village")
        .filter(pk=job_id).first()
    )
    if job is None or job.assignment.booking.farmer_id != farmer_id:
        return "not_owner", None
    booking = job.assignment.booking
    if booking.follow_up_bookings.exists():
        return "already", None
    offer = offer_for_job(job)
    if offer is None:
        return "not_offered", None
    return "ok", offer


def book_follow_up(job_id, farmer_id):
    """Create the follow-up booking once. Returns ``(outcome, booking)``.

    Outcome is "created", "already" (the existing booking comes back), "not_owner", "not_offered" or "invalid".
    """
    with transaction.atomic():
        job = (
            Job.objects.select_for_update().select_related("assignment__booking").filter(pk=job_id).first()
        )
        if job is None or job.assignment.booking.farmer_id != farmer_id:
            return "not_owner", None
        source = Booking.objects.select_for_update().select_related("farmer", "village__district", "machine_type").get(
            pk=job.assignment.booking_id,
        )
        existing = source.follow_up_bookings.first()
        if existing is not None:
            return "already", existing
        offer = offer_for_job(job)
        if offer is None:
            return "not_offered", None
        try:
            with transaction.atomic():
                booking = create_booking_from_bot(
                    farmer=source.farmer, machine_type=offer.machine_type, village=source.village,
                    area_value=offer.acres, area_unit=Booking.AreaUnit.ACRE,
                    preferred_from=offer.preferred_from, preferred_to=offer.preferred_to,
                    crop=FOLLOW_UP_CROP, source=Booking.Source.TELEGRAM_BUTTONS, follow_up_of=source,
                )
        except ValidationError:
            return "invalid", None
        except IntegrityError:
            return "already", source.follow_up_bookings.first()
    return "created", booking
