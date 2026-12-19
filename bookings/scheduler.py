"""Proposes a machine, operator and slot for a booking, in queue order.

The scheduler only proposes. It never writes an Assignment: a person confirms the proposal through the normal
assign form, so the rain rule, clash checks and notifications all still apply.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone as dt_timezone

from django.db.models import Q
from django.utils import timezone

from core.models import Operator
from .forms import ready_machines
from .groups import slot_length
from .models import Booking
from .queue import OPEN_STATUSES
from .rain import rain_status, waiting_message
from .schedule_views import assignments_in_window
from .scheduling import day_label, day_window, slot_windows, time_label
from .travel import distance_km, km_label, origin_from, travel_minutes


STEP = timedelta(minutes=15)
LOW = datetime(1900, 1, 1, tzinfo=dt_timezone.utc)
HIGH = datetime(2999, 1, 1, tzinfo=dt_timezone.utc)


@dataclass(frozen=True)
class Proposal:
    booking: Booking
    machine: object
    operator: object
    start: datetime
    end: datetime
    travel_minutes: int
    distance_km: object
    origin: object
    reason: str


def round_up_quarter(value):
    """``value`` in local time, moved forward to the next 15-minute mark (unchanged if already on one)."""
    local = timezone.localtime(value)
    rounded = local.replace(second=0, microsecond=0)
    if local.second or local.microsecond:
        rounded += timedelta(minutes=1)
    return rounded + timedelta(minutes=(-rounded.minute) % 15)


def is_free(busy, start, end):
    return not any(low < end and start < high for low, high in busy)


def proposal_reason(machine, operator, start, travel, origin, km):
    local = timezone.localtime(start)
    head = f"Earliest free slot: {machine} with {operator}, {time_label(local)} on {day_label(local)}"
    if origin is None:
        tail = "; no travel time, as the machine has no earlier job that day or base village"
    elif km is None:
        tail = f"; travel time unknown, {origin} has no coordinates"
    else:
        tail = f"; {travel} min travel from {origin} ({km_label(km)} km)"
    return f"{head}{tail}."


def no_proposal_message(booking):
    """Why nothing fits: the window runs up to and including ``preferred_to``."""
    return f"No free machine and operator before {day_label(booking.preferred_to + timedelta(days=1))}."


def propose(booking, *, now=None):
    """The earliest slot that fits ``booking`` on some ready machine and active operator, or None.

    Searches days from the later of today and ``preferred_from`` through ``preferred_to``. On each day it steps
    start times in 15-minute increments inside the working window (not before ``now`` on today). A slot needs the
    machine free for [start - travel, end) and the operator free for [start, end), counting each existing
    assignment's own travel. Ties go to less travel, then machine and operator names.
    """
    now = now or timezone.now()
    if booking.status not in OPEN_STATUSES or booking.assignments.filter(is_active=True).exists():
        return None
    today = timezone.localtime(now).date()
    first_day = max(today, booking.preferred_from)
    last_day = booking.preferred_to
    if first_day > last_day:
        return None
    duration = slot_length(booking)
    machines = list(ready_machines(booking.machine_type).select_related("base_village").order_by("name", "pk"))
    operators = list(
        Operator.objects.filter(is_active=True, can_operate=booking.machine_type).order_by("name", "pk")
    )
    if not machines or not operators:
        return None

    left = day_window(first_day)[0] - timedelta(days=1)
    right = day_window(last_day)[1]
    rows = list(
        assignments_in_window(left, right)
        .filter(Q(machine__in=machines) | Q(operator__in=operators))
        .select_related("booking__village")
    )
    machine_rows = {machine.pk: [] for machine in machines}
    operator_busy = {operator.pk: [] for operator in operators}
    for row in rows:
        bounds = slot_windows(row)
        if bounds is None:
            continue
        travel_start, _, end = bounds
        occupied = (travel_start or LOW, end or HIGH)
        if row.machine_id in machine_rows:
            machine_rows[row.machine_id].append(row)
        if row.operator_id in operator_busy:
            operator_busy[row.operator_id].append(occupied)

    for day in (first_day + timedelta(days=offset) for offset in range((last_day - first_day).days + 1)):
        opens, closes = day_window(day)
        if day == today:
            opens = max(opens, round_up_quarter(now))
        best = None
        machine_options = {}
        origin_km = {}
        for machine in machines:
            machine_busy = [slot_bounds(row) for row in machine_rows[machine.pk]]
            options = {}
            for start in _steps(opens, closes - duration):
                origin = origin_from(machine_rows[machine.pk], machine, start)
                travel = 0
                km = None
                if origin is not None:
                    if origin.pk not in origin_km:
                        origin_km[origin.pk] = (travel_minutes(origin, booking.village) or 0, distance_km(origin, booking.village))
                    travel, km = origin_km[origin.pk]
                if is_free(machine_busy, start - timedelta(minutes=travel), start + duration):
                    options[start] = (travel, origin, km)
            machine_options[machine.pk] = options
        for machine in machines:
            for operator in operators:
                for start, (travel, origin, km) in sorted(machine_options[machine.pk].items()):
                    if is_free(operator_busy[operator.pk], start, start + duration):
                        key = (start, travel, machine.name, operator.name)
                        if best is None or key < best[0]:
                            best = (key, machine, operator, start, travel, origin, km)
                        break
        if best is not None:
            _, machine, operator, start, travel, origin, km = best
            end = start + duration
            return Proposal(
                booking=booking, machine=machine, operator=operator, start=start, end=end,
                travel_minutes=travel, distance_km=km, origin=origin,
                reason=proposal_reason(machine, operator, start, travel, origin, km),
            )
    return None


def slot_bounds(row):
    """``(travel_start, end)`` of an assignment's occupied time, open ends as far-off sentinels."""
    bounds = slot_windows(row)
    if bounds is None:
        return LOW, LOW
    travel_start, _, end = bounds
    return travel_start or LOW, end or HIGH


def _steps(opens, last_start):
    start = opens
    while start <= last_start:
        yield start
        start += STEP


def next_in_queue(*, machine_type=None, now=None):
    """``(booking, proposal, skipped)`` for the first open, unassigned booking that can be placed.

    Walks bookings in fair queue order (created_at, pk). Bookings still waiting for rain are left out and listed in
    ``skipped`` as ``(booking, reason)``. If nothing can be placed, the booking is the first one that was not
    skipped for rain (or the very first booking when all were), with proposal None.
    """
    now = now or timezone.now()
    queue = (
        Booking.objects.filter(status__in=OPEN_STATUSES).exclude(assignments__is_active=True)
        .select_related("farmer", "village", "machine_type")
    )
    if machine_type is not None:
        queue = queue.filter(machine_type=machine_type)
    skipped = []
    first = first_unskipped = None
    for booking in queue.order_by("created_at", "pk"):
        first = first or booking
        status = rain_status(booking) if booking.requires_rain else None
        if status and status["waiting"]:
            skipped.append((booking, waiting_message(booking, status)))
            continue
        first_unskipped = first_unskipped or booking
        proposal = propose(booking, now=now)
        if proposal is not None:
            return booking, proposal, skipped
    return first_unskipped or first, None, skipped
