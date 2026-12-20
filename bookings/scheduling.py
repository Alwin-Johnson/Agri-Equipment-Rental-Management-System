from dataclasses import dataclass
from datetime import datetime, time, timedelta
from types import SimpleNamespace

from django.db.backends.postgresql.psycopg_any import DateTimeTZRange
from django.utils import timezone

from core.machine_status import machine_row
from core.models import OperatorUnavailability
from .models import Assignment


OPEN_HOUR = 6
CLOSE_HOUR = 20
HOUR = timedelta(hours=1)
UNAVAILABLE = {"Broken", "In service", "Service overdue", "Retired"}


def day_window(day, *, working=True):
    tz = timezone.get_default_timezone()
    if working:
        return (datetime.combine(day, time(OPEN_HOUR), tz), datetime.combine(day, time(CLOSE_HOUR), tz))
    return (datetime.combine(day, time.min, tz), datetime.combine(day + timedelta(days=1), time.min, tz))


def week_days(start):
    return [start + timedelta(days=offset) for offset in range(7)]


def machine_available(machine):
    return machine_row(machine)["status"] not in UNAVAILABLE


def slot_windows(assignment):
    slot = assignment.slot
    if slot.isempty:
        return None
    start, end = slot.lower, slot.upper
    travel_start = start - timedelta(minutes=assignment.travel_minutes) if start else None
    return travel_start, start, end


def bar_position(start, end, window):
    left, right = window
    start = max(start, left) if start else left
    end = min(end, right) if end else right
    if end <= start:
        return None
    return {
        "start": round(100 * (start - left) / (right - left), 6),
        "length": round(100 * (end - start) / (right - left), 6),
    }


def schedule_bar(assignment, window):
    occupied = slot_windows(assignment)
    if occupied is None:
        return None
    travel_start, start, end = occupied
    position = bar_position(start, end, window)
    travel = bar_position(travel_start, start, window) if assignment.travel_minutes and start else None
    if not position and not travel:
        return None
    return {"position": position, "travel": travel, "assignment": assignment}


def free_gaps(window, assignments, *, available=True):
    if not available:
        return []
    left, right = window
    occupied = []
    for assignment in assignments:
        bounds = slot_windows(assignment)
        if bounds is not None:
            start, _, end = bounds
            start, end = max(start or left, left), min(end or right, right)
            if start < end:
                occupied.append((start, end))
    gaps = []
    for start, end in sorted(occupied):
        if start > left:
            gaps.append((left, start))
        left = max(left, end)
    if left < right:
        gaps.append((left, right))
    return gaps


@dataclass(frozen=True)
class Alternative:
    machine: object
    operator: object
    start: datetime
    end: datetime
    label: str


# strftime's no-leading-zero codes (a dash after the percent sign) work on Linux and Mac
# but raise "Invalid format string" on Windows, so the zero is dropped by hand here.
# .github/workflows/checks.yml fails any PR that uses them.
def short_time(value):
    return f"{value.hour % 12 or 12}:{value:%M}"


def time_label(value):
    local = timezone.localtime(value, timezone.get_default_timezone())
    return f"{short_time(local)} {local:%p}"


def day_label(value):
    return f"{value.day} {value:%b}"


def range_label(start, end):
    first = time_label(start)
    last = time_label(end)
    if first[-2:] == last[-2:]:
        first = first[:-3]
    return f"{first} to {last}"


def clash_suggestions(machine, operator, start, end, travel_minutes, machines, operators, assignments, unavailabilities=()):
    start = timezone.localtime(start, timezone.get_default_timezone())
    end = timezone.localtime(end, timezone.get_default_timezone())
    duration = end - start
    travel = timedelta(minutes=travel_minutes)
    unavailability_rows = [unavailability_slot(u) for u in unavailabilities]

    def for_machine(resource):
        return [row for row in assignments if row.machine_id == resource.pk]

    def for_operator(resource):
        return [row for row in assignments if row.operator_id == resource.pk] + [
            row for row in unavailability_rows if row.operator_id == resource.pk
        ]

    def free(rows):
        return bool(free_gaps((start - travel, end), rows) == [(start - travel, end)])

    machine_rows = for_machine(machine)
    operator_rows = for_operator(operator)
    suggestions = []
    if free(operator_rows):
        for other in machines:
            if other.pk != machine.pk and machine_available(other) and free(for_machine(other)):
                suggestions.append(Alternative(other, operator, start, end, f"{other} is free then. Use {other}."))
                break
    if machine_available(machine):
        for day in (start.date(), start.date() + timedelta(days=1)):
            left, right = day_window(day)
            earliest = max(left, start - travel)
            if earliest >= right:
                continue
            gaps = free_gaps((earliest, right), machine_rows + operator_rows)
            match = next(((a + travel, a + travel + duration) for a, b in gaps if b - a >= travel + duration), None)
            if match and match[0] != start:
                new_start, new_end = match
                date_label = f" on {day_label(day)}" if day != start.date() else ""
                label = f"{machine} is free from {time_label(new_start)}{date_label}. Use {time_label(new_start)} – {time_label(new_end)}."
                suggestions.append(Alternative(machine, operator, new_start, new_end, label))
                break
    if machine_available(machine) and free(machine_rows) and not free(operator_rows):
        for other in operators:
            if other.pk != operator.pk and other.is_active and free(for_operator(other)):
                suggestions.append(Alternative(machine, other, start, end, f"{other} is free then. Use {other}."))
                break
    return suggestions


@dataclass(frozen=True)
class OperatorClash:
    assignment: object = None
    unavailability: object = None


def unavailability_window(unavailability):
    """Half-open local datetime range [start, end) covered by an OperatorUnavailability."""
    return (
        day_window(unavailability.start_date, working=False)[0],
        day_window(unavailability.end_date, working=False)[1],
    )


def unavailability_slot(unavailability):
    """Adapter with ``.slot`` and ``.travel_minutes`` so ``free_gaps`` can treat leave like an assignment."""
    start, end = unavailability_window(unavailability)
    return SimpleNamespace(
        operator_id=unavailability.operator_id,
        slot=DateTimeTZRange(start, end),
        travel_minutes=0,
    )


def _local_date_bounds(start, end):
    tz = timezone.get_default_timezone()
    first = timezone.localtime(start, tz).date()
    last = timezone.localtime(end - timedelta(microseconds=1), tz).date() if end > start else first
    return first, last


def operator_unavailabilities_in_window(operators, start, end):
    first, last = _local_date_bounds(start, end)
    return OperatorUnavailability.objects.filter(
        operator__in=operators,
        start_date__lte=last,
        end_date__gte=first,
    )


def operator_busy_clash(operator, start, end, *, select_booking=False):
    """Return an ``OperatorClash`` if ``operator`` has an overlapping assignment or leave, else ``None``."""
    qs = Assignment.objects.filter(is_active=True, operator=operator, slot__overlap=DateTimeTZRange(start, end))
    if select_booking:
        qs = qs.select_related("booking__farmer")
    if clash := qs.first():
        return OperatorClash(assignment=clash)
    if leave := operator_unavailabilities_in_window([operator], start, end).first():
        return OperatorClash(unavailability=leave)
    return None


def busy_operator_ids(operators, start, end):
    """IDs of ``operators`` that have an active assignment or leave overlapping ``[start, end)``."""
    busy = set(
        Assignment.objects.filter(is_active=True, operator__in=operators, slot__overlap=DateTimeTZRange(start, end))
        .values_list("operator_id", flat=True)
    )
    busy.update(operator_unavailabilities_in_window(operators, start, end).values_list("operator_id", flat=True))
    return busy


def unavailability_message(operator, unavailability):
    if unavailability.start_date == unavailability.end_date:
        when = f"on {day_label(unavailability.start_date)}"
    else:
        when = f"from {day_label(unavailability.start_date)} to {day_label(unavailability.end_date)}"
    reason = f" ({unavailability.reason})" if unavailability.reason else ""
    return f"{operator} is unavailable {when}{reason}"
