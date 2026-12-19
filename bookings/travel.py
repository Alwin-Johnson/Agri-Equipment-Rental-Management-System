"""Travel time between villages: straight-line distance at a fixed road speed, rounded up to 5 minutes.

Trigonometry runs on floats; every value that leaves this module is a Decimal (km) or an int (minutes).
"""

from collections import namedtuple
from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal
import math

from django.db.backends.postgresql.psycopg_any import DateTimeTZRange
from django.db.models import Max
from django.utils import timezone

from .models import Assignment
from .scheduling import day_label, day_window, time_label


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


LOW = datetime(1900, 1, 1, tzinfo=dt_timezone.utc)
HIGH = datetime(2999, 1, 1, tzinfo=dt_timezone.utc)
# kind: "slot" (the jobs overlap), "new_travel" (the new job's travel runs into an earlier job),
# "existing_travel" (an existing job's travel runs into the new job).
Clash = namedtuple("Clash", "assignment kind")


def occupancy(assignment):
    """``(start, end)`` of the time an active assignment keeps its machine: from ``travel_minutes`` before its slot to its end.

    This is the one definition of machine occupancy. The assign clash check and the scheduler both use it.
    """
    slot = assignment.slot
    start = slot.lower - timedelta(minutes=assignment.travel_minutes) if slot.lower else LOW
    return start, slot.upper or HIGH


def overlaps(first_start, first_end, second_start, second_end):
    """Half-open intervals: back-to-back is not an overlap."""
    return first_start < second_end and second_start < first_end


def machine_busy_clash(machine, start, end, travel_minutes, exclude_booking=None):
    """The active assignment that stops ``machine`` doing a job from ``start`` to ``end``, or None.

    The new job occupies [start - travel_minutes, end), whether the travel was typed or worked out. Each existing
    assignment occupies ``occupancy()``. The query reads only rows that could overlap, widened by the largest travel
    on this machine (one aggregate query), and the exact test runs in Python.
    """
    new_start = start - timedelta(minutes=travel_minutes)
    widest = Assignment.objects.filter(machine=machine, is_active=True).aggregate(widest=Max("travel_minutes"))["widest"] or 0
    margin = timedelta(minutes=widest)
    rows = Assignment.objects.filter(
        machine=machine, is_active=True, slot__overlap=DateTimeTZRange(new_start - margin, end + margin),
    )
    if exclude_booking is not None:
        rows = rows.exclude(booking=exclude_booking)
    for row in rows.select_related("booking__farmer").order_by("slot", "pk"):
        if row.slot.isempty or not overlaps(new_start, end, *occupancy(row)):
            continue
        lower, upper = row.slot.lower or LOW, row.slot.upper or HIGH
        if overlaps(start, end, lower, upper):
            kind = "slot"
        elif upper <= start:
            kind = "new_travel"
        else:
            kind = "existing_travel"
        return Clash(row, kind)
    return None


def moment(value):
    """'9:00 AM on 20 Dec' in local time."""
    local = timezone.localtime(value)
    return f"{time_label(local)} on {day_label(local)}"


def describe_machine_clash(machine, clash, start, travel_minutes):
    """Plain-English reason for a travel-window clash, naming the other booking's farmer."""
    row = clash.assignment
    farmer = row.booking.farmer
    if clash.kind == "existing_travel":
        return f"{machine} is still travelling to {farmer}'s field until {moment(row.slot.lower)}."
    if clash.kind == "new_travel":
        leave = start - timedelta(minutes=travel_minutes)
        return (
            f"{machine} would have to leave at {moment(leave)} to get there, "
            f"but it is busy with {farmer}'s job until {moment(row.slot.upper)}."
        )
    return f"{machine} is already booked for {farmer} from {moment(row.slot.lower)} to {moment(row.slot.upper)}."
