"""Machines and operators that are free for a slot, nearest first, labelled for the assign form.

Only proposes the order. The assign view still checks every clash when the form is saved.
"""

from collections import namedtuple
from dataclasses import dataclass

from django.db.models import Q
from django.utils import timezone

from .models import Assignment
from .scheduling import busy_operator_ids, day_window, time_label
from .travel import machine_busy_clash, previous_job, road_travel

UNKNOWN = float("inf")
# One free machine: travel minutes (None if unknown), its previous job today (or None) and where it is now.
Candidate = namedtuple("Candidate", "machine minutes last origin")


@dataclass(frozen=True)
class Option:
    item: object  # a Machine or an Operator
    label: str


def _free_machine_candidates(booking, start, end, machines, today):
    machine_last = {m.pk: previous_job([r for r in today if m.pk in (r.machine_id, r.companion_machine_id)], start) for m in machines}
    places = [m.base_village for m in machines] + [row.booking.village for row in machine_last.values() if row]
    times = road_travel(places, booking.village)
    free = []
    for machine in machines:
        last = machine_last[machine.pk]
        origin = last.booking.village if last else machine.base_village
        minutes = times[origin.pk][0] if origin else None
        if not machine_busy_clash(machine, start, end, minutes or 0):
            free.append(Candidate(machine, minutes, last, origin))
    free.sort(key=lambda c: (UNKNOWN if c.minutes is None else c.minutes, c.machine.name, c.machine.pk))
    return free


def assign_options(booking, start, end, machines, operators, selected_machine=None, companion_machines=None):
    """``(machine options, operator options)`` free from ``start`` to ``end``, best first.

    When ``companion_machines`` is provided, returns ``(machine options, operator options, companion options)``.
    """
    machines = list(machines.select_related("base_village"))
    companions = list(companion_machines.select_related("base_village")) if companion_machines is not None else []
    all_machines = machines + companions
    operators = list(operators)
    day_start, day_end = day_window(timezone.localtime(start).date(), working=False)
    today = list(
        Assignment.objects.filter(is_active=True, slot__endswith__gte=day_start, slot__startswith__lt=day_end)
        .filter(Q(machine__in=all_machines) | Q(companion_machine__in=all_machines) | Q(operator__in=operators))
        .select_related("booking__village")
    )
    free = _free_machine_candidates(booking, start, end, machines, today)
    machine_options = [Option(c.machine, machine_label(c)) for c in free]

    operator_last = {o.pk: previous_job([r for r in today if r.operator_id == o.pk], start) for o in operators}
    places = [row.booking.village for row in operator_last.values() if row]
    chosen = next((c for c in free if c.machine.pk == selected_machine), free[0] if free else None)
    crew = chosen.last.operator_id if chosen and chosen.last else None
    garage = chosen.machine.base_village if chosen else None
    if garage:
        places.append(garage)
    times = road_travel(places, booking.village)
    garage_minutes = times[garage.pk][0] if garage else None

    busy = busy_operator_ids(operators, start, end)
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
    operator_options = [option for _, option in ranked]
    if companion_machines is None:
        return machine_options, operator_options
    free_companions = _free_machine_candidates(booking, start, end, companions, today)
    return machine_options, operator_options, [Option(c.machine, machine_label(c)) for c in free_companions]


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
