"""Missed calls: record a ring from a phone, call it back, and turn it into a booking."""

from functools import partial
from urllib.parse import urlencode

from django.db import IntegrityError, transaction
from django.urls import reverse
from django.utils import timezone

from core.models import Farmer
from core.phones import matching_mobile_numbers, normalize_indian_phone
from notifications.service import notify

from .models import MissedCall


OPEN_STATUSES = (MissedCall.Status.OPEN, MissedCall.Status.NO_ANSWER)
ACK_TEXT = "आपकी मिस्ड कॉल मिल गई है। KhetSaathi टीम जल्द ही आपको कॉल करेगी।"


def record_missed_call(phone, provider="", at=None):
    """Record one ring. Repeat calls from a number with an open record only bump that record."""
    number = normalize_indian_phone(phone)
    if number is None:
        raise ValueError("Enter a valid 10-digit Indian mobile number.")
    at = at or timezone.now()
    farmer = matching_mobile_numbers(Farmer.objects.all(), number).first()
    with transaction.atomic():
        call = MissedCall.objects.select_for_update().filter(phone=number, status__in=OPEN_STATUSES).first()
        created = False
        if call is None:
            try:
                with transaction.atomic():
                    call = MissedCall.objects.create(
                        phone=number, farmer=farmer, first_at=at, last_at=at, count=1, provider=provider[:40],
                    )
                created = True
            except IntegrityError:
                # A parallel request opened the record first; fold into it.
                call = MissedCall.objects.select_for_update().get(phone=number, status__in=OPEN_STATUSES)
        if not created:
            call.count += 1
            call.last_at = max(call.last_at, at)
            if call.farmer_id is None and farmer is not None:
                call.farmer = farmer
            call.save(update_fields=["count", "last_at", "farmer", "updated_at"])
        if created and farmer is not None and farmer.telegram_chat_id:
            transaction.on_commit(partial(
                notify, farmer=farmer, template_key="missed_call_ack", text=ACK_TEXT, channel="telegram",
            ))
    return call


def open_missed_calls():
    return MissedCall.objects.filter(status__in=OPEN_STATUSES).select_related("farmer__village").order_by("first_at", "pk")


def booking_start_url(call):
    """Where Start booking goes: the booking form for a known farmer, the farmer form (phone filled in) otherwise."""
    if call.farmer_id:
        query = {"farmer": call.farmer_id, "village": call.farmer.village_id, "source": "MISSED_CALL", "missed_call": call.pk}
        return f"{reverse('bookings:new')}?{urlencode(query)}"
    return f"{reverse('core:farmer-new')}?{urlencode({'phone': call.phone, 'missed_call': call.pk})}"


def attach_start_urls(calls):
    for call in calls:
        call.start_url = booking_start_url(call)
    return calls


def booking_url_for_farmer(farmer, missed_call_pk):
    query = {"farmer": farmer.pk, "village": farmer.village_id, "source": "MISSED_CALL", "missed_call": missed_call_pk}
    return f"{reverse('bookings:new')}?{urlencode(query)}"


def mark_booked(missed_call_id, booking, user):
    """Link an open missed call to the booking saved for the same phone number. Anything else is ignored."""
    try:
        pk = int(missed_call_id)
    except (TypeError, ValueError):
        return None
    call = MissedCall.objects.select_for_update().filter(pk=pk, status__in=OPEN_STATUSES).first()
    if call is None or normalize_indian_phone(booking.farmer.phone) != call.phone:
        return None
    call.status = MissedCall.Status.BOOKED
    call.booking = booking
    call.handled_by = user
    if call.farmer_id is None:
        call.farmer = booking.farmer
    call.save(update_fields=["status", "booking", "handled_by", "farmer", "updated_at"])
    return call
