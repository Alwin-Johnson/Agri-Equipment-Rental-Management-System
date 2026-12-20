from decimal import Decimal

from django import template

from ..rain import RAIN_THRESHOLD_MM, OPEN_STATUSES, rain_status

register = template.Library()


@register.simple_tag
def rain_for(booking, totals):
    """Rain position for a booking from a ``{village_id: mm}`` dict. ``chip`` is set when an open booking is waiting."""
    status = rain_status(booking, mm=(totals or {}).get(booking.village_id, Decimal("0")))
    status["chip"] = status["waiting"] and booking.status in OPEN_STATUSES
    return status


@register.simple_tag
def village_rain(village_id, totals):
    """Season total and ready flag for a village from a ``{village_id: mm}`` dict."""
    mm = (totals or {}).get(village_id, Decimal("0"))
    return {"mm": mm, "ready": mm >= RAIN_THRESHOLD_MM, "pct": int(min(mm / RAIN_THRESHOLD_MM, 1) * 100)}


@register.simple_tag
def affected_bookings(village_id, counts):
    return (counts or {}).get(village_id, 0)
