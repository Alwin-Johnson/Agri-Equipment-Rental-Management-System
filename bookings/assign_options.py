"""Machines and operators that are free for a slot, nearest first, labelled for the assign form.

Only proposes the order. The assign view still checks every clash when the form is saved.
"""

from collections import namedtuple
from dataclasses import dataclass

from django.db.backends.postgresql.psycopg_any import DateTimeTZRange
from django.db.models import Q
from django.utils import timezone

from .models import Assignment
from .scheduling import day_window, time_label
from .travel import machine_busy_clash, previous_job, road_travel

UNKNOWN = float("inf")
# One free machine: travel minutes (None if unknown), its previous job today (or None) and where it is now.
Candidate = namedtuple("Candidate", "machine minutes last origin")


@dataclass(frozen=True)
class Option:
    item: object  # a Machine or an Operator
    label: str


def assign_options(booking, start, end, machines, operators, selected_machine=None):
    """``(machine options, operator options)`` free from ``start`` to ``end``, best first. ``selected_machine`` is a pk.

    Machines: free for the slot plus the travel to it, sorted by travel time (unknown last). A machine is at its
    last job's village if that job ended earlier the same day, otherwise at its garage (base village).

    Operators: free for the slot. First whoever was on the chosen machine (``selected_machine`` if it is free,
    otherwise the top machine) in its previous job that day, then by travel from their own last job that day,
    then those with no earlier job, who count as being at that machine's garage. Ties go to the fewest hours
    booked that day.
    """
    machines = list(machines.select_related("base_village"))
    operators = list(operators)
    day_start, day_end = day_window(timezone.localtime(start).date(), working=False)
    today = list(
        Assignment.objects.filter(is_active=True, slot__endswith__gte=day_start, slot__startswith__lt=day_end)
        .filter(Q(machine__in=machines) | Q(operator__in=operators))
        .select_related("booking__village")
    )
    machine_last = {m.pk: previous_job([r for r in today if r.machine_id == m.pk], start) for m in machines}
    operator_last = {o.pk: previous_job([r for r in today if r.operator_id == o.pk], start) for o in operators}
    places = [m.base_village for m in machines]
    places += [row.booking.village for row in [*machine_last.values(), *operator_last.values()] if row]
    times = road_travel(places, booking.village)

    free = []
    for machine in machines:
        last = machine_last[machine.pk]
        origin = last.booking.village if last else machine.base_village
        minutes = times[origin.pk][0] if origin else None
        # ponytail: two queries per machine; a fleet of one type is small. Batch them if it grows.
        if not machine_busy_clash(machine, start, end, minutes or 0):
            free.append(Candidate(machine, minutes, last, origin))
    free.sort(key=lambda c: (UNKNOWN if c.minutes is None else c.minutes, c.machine.name, c.machine.pk))
    machine_options = [Option(c.machine, machine_label(c)) for c in free]

    chosen = next((c for c in free if c.machine.pk == selected_machine), free[0] if free else None)
    crew = chosen.last.operator_id if chosen and chosen.last else None
    garage = chosen.machine.base_village if chosen else None
    garage_minutes = times[garage.pk][0] if garage else None

    busy = set(
        Assignment.objects.filter(is_active=True, operator__in=operators, slot__overlap=DateTimeTZRange(start, end))
        .values_list("operator_id", flat=True)
    )
    ranked = []
    for operator in operators:
        if operator.pk in busy:
            continue
        last = operator_last[operator.pk]
        booked = booked_hours([r for r in today if r.operator_id == operator.pk], day_start, day_end)
        if operator.pk == crew:
            key, reason = (0, 0, 0), "on this machine already"
        elif last:
            minutes = times[last.booking.village_id][0]
            key = (1, UNKNOWN if minutes is None else minutes, 0)
            reason = "travel unknown" if minutes is None else f"{minutes} min away"
        else:
            key = (1, UNKNOWN if garage_minutes is None else garage_minutes, 1)
            reason = "no earlier job today"
        if booked:
            reason += f" · {booked:g} h booked today"
        ranked.append(((*key, booked, operator.name, operator.pk), Option(operator, f"{operator} · {reason}")))
    ranked.sort(key=lambda row: row[0])
    return machine_options, [option for _, option in ranked]


def machine_label(candidate):
    """'Tractor 4 · 10 min · at Kampel (free from 2:00 PM)' or 'Tractor 2 · 45 min · at garage (Mhow)'."""
    travel = "travel unknown" if candidate.minutes is None else f"{candidate.minutes} min"
    if candidate.last:
        where = f"at {candidate.origin.name} (free from {time_label(candidate.last.slot.upper)})"
    elif candidate.origin:
        where = f"at garage ({candidate.origin.name})"
    else:
        where = "no garage set"
    return f"{candidate.machine} · {travel} · {where}"


def booked_hours(rows, day_start, day_end):
    """Hours of ``rows`` that fall inside the day, to one decimal place."""
    seconds = sum(
        (min(row.slot.upper, day_end) - max(row.slot.lower, day_start)).total_seconds()
        for row in rows if not row.slot.isempty and row.slot.lower and row.slot.upper
    )
    return round(seconds / 3600, 1)
