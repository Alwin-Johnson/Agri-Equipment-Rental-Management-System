"""Travel time between villages: straight-line distance at a fixed road speed, rounded up to 5 minutes.

Trigonometry runs on floats; every value that leaves this module is a Decimal (km) or an int (minutes).
"""

from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal
import math

from django.utils import timezone

from .models import Assignment
from .scheduling import day_window


TRAVEL_SPEED_KMH = Decimal("25")
EARTH_RADIUS_KM = 6371.0
ROUND_TO_MINUTES = 5


def distance_km(a, b):
    """Great-circle (haversine) distance in km between two villages, to 0.01 km.

    None when either village has no coordinates. The same village is 0.
    """
    if a is None or b is None:
        return None
    if a.pk == b.pk:
        return Decimal("0.00")
    if None in (a.lat, a.lng, b.lat, b.lng):
        return None
    lat1, lng1, lat2, lng2 = (math.radians(float(value)) for value in (a.lat, a.lng, b.lat, b.lng))
    hav = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lng2 - lng1) / 2) ** 2
    km = 2 * EARTH_RADIUS_KM * math.asin(min(1.0, math.sqrt(hav)))
    return Decimal(str(km)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def travel_minutes(from_village, to_village, speed_kmh=TRAVEL_SPEED_KMH):
    """Minutes to drive between two villages: km / speed, rounded up to the next 5 minutes.

    0 for the same village, None when the distance is unknown.
    """
    km = distance_km(from_village, to_village)
    if km is None:
        return None
    if km == 0:
        return 0
    minutes = (km / speed_kmh * 60).to_integral_value(rounding=ROUND_CEILING)
    steps = (minutes / ROUND_TO_MINUTES).to_integral_value(rounding=ROUND_CEILING)
    return int(steps) * ROUND_TO_MINUTES


def origin_from(assignments, machine, start):
    """The village a machine comes from for a job starting at ``start``, using rows already loaded.

    That is the village of the latest active assignment of this machine that ends on the same local day, at or
    before ``start``. Failing that, the machine's base village. ``assignments`` needs ``booking__village`` loaded.
    """
    local_day = timezone.localtime(start).date()
    day_start = day_window(local_day, working=False)[0]
    best = None
    for row in assignments:
        if row.machine_id != machine.pk or not row.is_active or row.slot.isempty or row.slot.upper is None:
            continue
        ends = row.slot.upper
        if ends > start or ends < day_start:
            continue
        if best is None or ends > best.slot.upper:
            best = row
    if best is not None:
        return best.booking.village
    return machine.base_village


def machine_origin(machine, start):
    """DB version of ``origin_from``: the machine's village for a job starting at ``start``, or None."""
    day_start = day_window(timezone.localtime(start).date(), working=False)[0]
    rows = Assignment.objects.filter(
        machine=machine, is_active=True, slot__endswith__lte=start, slot__endswith__gte=day_start,
    ).select_related("booking__village")
    return origin_from(rows, machine, start)


def travel_for(machine, booking, start):
    """``(minutes, km, origin)`` for the machine taking ``booking`` with a job starting at ``start``.

    Minutes are 0 when there is no origin or no coordinates; ``origin`` or ``km`` being None tells the caller why.
    """
    origin = machine_origin(machine, start)
    if origin is None:
        return 0, None, None
    minutes = travel_minutes(origin, booking.village)
    return (minutes or 0), distance_km(origin, booking.village), origin


def km_label(km):
    """Kilometres without trailing zeros: Decimal('7.40') -> '7.4', Decimal('21.00') -> '21'."""
    return format(km.normalize(), "f")


def travel_note(minutes, km, origin):
    """Plain-English travel line, e.g. 'Travel: 20 min (7.4 km from Simrol)'."""
    if origin is None:
        return "Travel: no earlier job or base village to measure from."
    if km is None:
        return f"Travel: {minutes} min (no coordinates for {origin.name})."
    return f"Travel: {minutes} min ({km_label(km)} km from {origin.name})"
