"""Shared helpers for the ``seed_season`` command (see seed_season.py).

Everything the season seed creates is marked with ``MARK`` at the start of a note, so a second run can tell.
No helper here sends a message or touches NotificationLog.
"""
from collections import defaultdict
from datetime import datetime, time, timedelta
from decimal import Decimal, ROUND_HALF_UP

from django.db.backends.postgresql.psycopg_any import DateTimeTZRange
from django.utils import timezone

from bookings.models import Assignment, Booking, MachineReservation
from bookings.travel import occupancy
from core.models import OperatorUnavailability

MARK = "[season]"
OPEN_HOUR, CLOSE_HOUR = 6, 20
DIESEL_PRICE_BASE = Decimal("88.00")


def tz():
    return timezone.get_default_timezone()


def at(day, hour, minute=0):
    return datetime.combine(day, time(hour, minute), tzinfo=tz())


def local_date(moment):
    return timezone.localtime(moment).date()


def money(value):
    return Decimal(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def tenth(value):
    return Decimal(str(round(float(value), 1))).quantize(Decimal("0.1"))


def half(value):
    """A number rounded to the nearest 0.5 as a Decimal, never below 0.5."""
    return max(Decimal("0.5"), Decimal(str(round(float(value) * 2) / 2)).quantize(Decimal("0.01")))


def set_times(model, pk, **fields):
    """Backdate auto_now columns. A queryset update skips ``auto_now_add`` / ``auto_now``."""
    model.objects.filter(pk=pk).update(**fields)


class _Slot:
    def __init__(self, start, end, travel):
        self.slot = DateTimeTZRange(start, end)
        self.travel_minutes = travel


def machine_window(start, end, travel):
    """What a machine is busy for: the project's own ``occupancy`` rule (travel before the slot, then the slot)."""
    return occupancy(_Slot(start, end, travel))


class Busy:
    """Who is busy when. Loaded from the database first, then fed every row this command creates.

    Machines are busy for their occupancy (travel + slot), operators for the slot only. This is a planning aid:
    the database exclusion constraints stay the final word, and callers still catch IntegrityError.
    """

    def __init__(self):
        self.machines = defaultdict(list)
        self.operators = defaultdict(list)
        self.leave = set()
        self.operator_hours = defaultdict(float)

    @staticmethod
    def _days(start, end):
        day, last = local_date(start), local_date(end - timedelta(seconds=1))
        while day <= last:
            yield day
            day += timedelta(days=1)

    def load(self, since):
        reservations = MachineReservation.objects.filter(is_active=True, slot__endswith__gt=since)
        for machine_id, slot, travel in reservations.values_list("machine_id", "slot", "travel_minutes"):
            if slot.isempty or slot.lower is None or slot.upper is None:
                continue
            self.add_machine(machine_id, *machine_window(slot.lower, slot.upper, travel))
        for operator_id, slot in Assignment.objects.filter(is_active=True, slot__endswith__gt=since).values_list(
            "operator_id", "slot",
        ):
            if slot.isempty or slot.lower is None or slot.upper is None:
                continue
            self.add_operator(operator_id, slot.lower, slot.upper)
        for row in OperatorUnavailability.objects.filter(end_date__gte=local_date(since)):
            day = row.start_date
            while day <= row.end_date:
                self.leave.add((row.operator_id, day))
                day += timedelta(days=1)

    def add_machine(self, machine_id, start, end):
        for day in self._days(start, end):
            self.machines[(machine_id, day)].append((start, end))

    def add_operator(self, operator_id, start, end):
        for day in self._days(start, end):
            self.operators[(operator_id, day)].append((start, end))
        self.operator_hours[(operator_id, local_date(start))] += (end - start).total_seconds() / 3600

    def machine_free(self, machine_id, start, end):
        return not any(
            start < other_end and other_start < end
            for day in self._days(start, end) for other_start, other_end in self.machines[(machine_id, day)]
        )

    def operator_free(self, operator_id, start, end):
        if any((operator_id, day) in self.leave for day in self._days(start, end)):
            return False
        return not any(
            start < other_end and other_start < end
            for day in self._days(start, end) for other_start, other_end in self.operators[(operator_id, day)]
        )

    def reserve(self, assignment_slot):
        """Record a planned (machine, companion, operator, start, end, travel) tuple."""
        machine_id, companion_id, operator_id, start, end, travel = assignment_slot
        window_start, window_end = machine_window(start, end, travel)
        self.add_machine(machine_id, window_start, window_end)
        if companion_id:
            self.add_machine(companion_id, window_start, window_end)
        self.add_operator(operator_id, start, end)


def booking_status_open():
    return (Booking.Status.REQUESTED, Booking.Status.QUEUED)
