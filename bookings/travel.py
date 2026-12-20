"""Travel time between villages, rounded up to 5 minutes.

Road times come from OSRM (cached in ``VillageTravel``); without them it is straight-line distance at a fixed
road speed. Trigonometry runs on floats; every value that leaves this module is a Decimal (km) or an int (minutes).
"""

from collections import namedtuple
from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal
import logging
import math

import httpx
from django.conf import settings
from django.db.backends.postgresql.psycopg_any import DateTimeTZRange
from django.db.models import Max
from django.utils import timezone

from .models import Assignment, MachineReservation, VillageTravel
from .scheduling import day_label, day_window, time_label


TRAVEL_SPEED_KMH = Decimal("25")
EARTH_RADIUS_KM = 6371.0
ROUND_TO_MINUTES = 5
OSRM_TIMEOUT_SECONDS = 3

logger = logging.getLogger(__name__)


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
    return round_up_minutes(km / speed_kmh * 60)


def round_up_minutes(minutes):
    """A Decimal number of minutes, rounded up to the next whole 5 minutes."""
    whole = minutes.to_integral_value(rounding=ROUND_CEILING)
    steps = (whole / ROUND_TO_MINUTES).to_integral_value(rounding=ROUND_CEILING)
    return int(steps) * ROUND_TO_MINUTES


def has_coordinates(village):
    return village.lat is not None and village.lng is not None


def road_travel(origins, destination):
    """``{village pk: (minutes, km)}`` from each origin village to ``destination``.

    Cached OSRM road times first, then one OSRM table request for the rest, then the straight-line estimate
    (``travel_minutes``, ``distance_km``) for anything OSRM could not answer. Minutes and km are None when unknown.
    """
    origins = {village.pk: village for village in origins if village is not None}
    found = {
        row.from_village_id: (row.minutes, row.km)
        for row in VillageTravel.objects.filter(from_village_id__in=origins, to_village=destination)
    }
    missing = [
        village for pk, village in origins.items()
        if pk not in found and pk != destination.pk and has_coordinates(village)
    ]
    if missing and has_coordinates(destination):
        found.update(osrm_travel(missing, destination))
    for pk, village in origins.items():
        if pk not in found:
            found[pk] = (travel_minutes(village, destination), distance_km(village, destination))
    return found


def osrm_travel(origins, destination):
    """Ask OSRM for road travel from every origin to ``destination`` in one request and cache what it answers.

    Only village coordinates are sent. Returns ``{}`` when OSRM is turned off (empty ``OSRM_URL``) or fails.
    """
    if not settings.OSRM_URL:
        return {}
    points = ";".join(f"{village.lng},{village.lat}" for village in [*origins, destination])
    sources = ";".join(str(index) for index in range(len(origins)))
    url = (
        f"{settings.OSRM_URL.rstrip('/')}/table/v1/driving/{points}"
        f"?sources={sources}&destinations={len(origins)}&annotations=duration,distance"
    )
    found = {}
    try:
        response = httpx.get(url, headers={"User-Agent": "KhetSaathi/1.0"}, timeout=OSRM_TIMEOUT_SECONDS)
        response.raise_for_status()
        data = response.json()
        if data.get("code") != "Ok":
            raise ValueError(data.get("code"))
        for village, (seconds,), (metres,) in zip(origins, data["durations"], data["distances"], strict=True):
            if seconds is not None and metres is not None:
                km = (Decimal(str(metres)) / 1000).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                found[village.pk] = (round_up_minutes(Decimal(str(seconds)) / 60), km)
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as error:
        logger.warning("OSRM travel lookup failed, using straight-line distance: %s", error)
        return {}
    VillageTravel.objects.bulk_create(
        [VillageTravel(from_village_id=pk, to_village=destination, minutes=minutes, km=km)
         for pk, (minutes, km) in found.items()],
        ignore_conflicts=True,
    )
    return found


def previous_job(assignments, start):
    """The latest active assignment in ``assignments`` that ends on the local day of ``start``, at or before it."""
    day_start = day_window(timezone.localtime(start).date(), working=False)[0]
    best = None
    for row in assignments:
        if not row.is_active or row.slot.isempty or row.slot.upper is None:
            continue
        ends = row.slot.upper
        if ends > start or ends < day_start:
            continue
        if best is None or ends > best.slot.upper:
            best = row
    return best


def origin_from(assignments, machine, start):
    """The village a machine comes from for a job starting at ``start``, using rows already loaded.

    That is the village of the latest active assignment of this machine that ends on the same local day, at or
    before ``start``. Failing that, the machine's base village. ``assignments`` needs ``booking__village`` loaded.
    """
    best = previous_job([row for row in assignments if row.machine_id == machine.pk], start)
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

    Road time when OSRM knows it, else straight line (see ``road_travel``). Minutes are 0 when there is no origin
    or no coordinates; ``origin`` or ``km`` being None tells the caller why.
    """
    origin = machine_origin(machine, start)
    if origin is None:
        return 0, None, None
    minutes, km = road_travel([origin], booking.village)[origin.pk]
    return (minutes or 0), km, origin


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
    widest = MachineReservation.objects.filter(machine=machine, is_active=True).aggregate(widest=Max("travel_minutes"))["widest"] or 0
    margin = timedelta(minutes=widest)
    rows = MachineReservation.objects.filter(
        machine=machine, is_active=True, slot__overlap=DateTimeTZRange(new_start - margin, end + margin),
    )
    if exclude_booking is not None:
        rows = rows.exclude(assignment__booking=exclude_booking)
    for row in rows.select_related("assignment__booking__farmer").order_by("slot", "pk"):
        if row.slot.isempty or not overlaps(new_start, end, *occupancy(row)):
            continue
        lower, upper = row.slot.lower or LOW, row.slot.upper or HIGH
        if overlaps(start, end, lower, upper):
            kind = "slot"
        elif upper <= start:
            kind = "new_travel"
        else:
            kind = "existing_travel"
        return Clash(row.assignment, kind)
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
