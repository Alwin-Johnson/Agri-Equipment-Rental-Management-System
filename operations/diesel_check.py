"""Diesel-loss check: litres filled against the engine hours the work took.

The norm is MachineType.expected_litres_per_hour. Diesel the work can explain is norm x engine hours x
DIESEL_TOLERANCE (30% headroom for idling and travel by default). Litres above that, by at least
MIN_EXCESS_LITRES, are flagged. A machine type with no norm is never flagged. All maths is Decimal.

Work counts for a window when a finished job's own start and end overlap it. Its whole hours count, so a job
that runs across the window edge is not split.
"""
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP

from django.conf import settings
from django.db.models import Sum
from django.utils import timezone

from core.models import Machine
from operations.models import DieselFill, Job


DEFAULT_TOLERANCE = Decimal("1.30")
MIN_EXCESS_LITRES = Decimal("10")
ZERO = Decimal("0")
HUNDREDTH = Decimal("0.01")
TENTH = Decimal("0.1")


def tolerance():
    return Decimal(str(getattr(settings, "DIESEL_TOLERANCE", DEFAULT_TOLERANCE)))


def money(value):
    return Decimal(value).quantize(HUNDREDTH, rounding=ROUND_HALF_UP)


def plain(value, places=HUNDREDTH):
    """A Decimal as text without trailing zeros: 60.00 -> 60, 2.50 -> 2.5."""
    return format(Decimal(value).quantize(places, rounding=ROUND_HALF_UP).normalize(), "f")


@dataclass(frozen=True)
class DieselCheck:
    machine: Machine | None
    start: object
    end: object
    litres: Decimal
    cost: Decimal
    hours: Decimal
    norm: Decimal | None
    expected: Decimal | None  # norm x hours, before tolerance
    allowed: Decimal | None  # expected x tolerance: what the work can explain
    excess: Decimal  # litres above allowed, never negative
    excess_cost: Decimal  # excess at the window's average price per litre
    no_work: bool  # diesel filled, but no finished job in the window
    flagged: bool


def summarise(machine, start, end, litres, cost, hours):
    """The check for one window, from totals. Pure, so the rule can be tested without the database."""
    norm = machine.machine_type.expected_litres_per_hour if machine else None
    litres, cost, hours = Decimal(litres), Decimal(cost), Decimal(hours)
    if norm is None:
        return DieselCheck(machine, start, end, litres, cost, hours, None, None, None, ZERO, ZERO, False, False)

    expected = norm * hours
    allowed = expected * tolerance()
    excess = max(ZERO, litres - allowed).quantize(HUNDREDTH, rounding=ROUND_HALF_UP)
    rate = cost / litres if litres else ZERO
    flagged = excess >= MIN_EXCESS_LITRES
    return DieselCheck(
        machine, start, end, litres, cost, hours, norm,
        money(expected), money(allowed), excess, money(excess * rate),
        no_work=flagged and hours == ZERO, flagged=flagged,
    )


def check_machine(machine, start, end):
    """The fills and finished work for one machine between start and end, checked against its norm."""
    fills = DieselFill.objects.filter(machine=machine, filled_at__gte=start, filled_at__lt=end).aggregate(
        litres=Sum("litres", default=ZERO), cost=Sum("cost", default=ZERO),
    )
    jobs = Job.objects.filter(
        assignment__machine=machine, started_at__isnull=False, ended_at__isnull=False,
        started_at__lt=end, ended_at__gt=start,
    )
    hours = sum((max(ZERO, job.hours_worked) for job in jobs if job.hours_worked is not None), ZERO)
    return summarise(machine, start, end, fills["litres"], fills["cost"], hours)


def flagged_machines(window_days=7, now=None):
    """Flagged checks for every machine with a norm, over the last window_days, largest excess cost first."""
    now = now or timezone.now()
    start = now - timedelta(days=window_days)
    machines = Machine.objects.exclude(status=Machine.Status.RETIRED).select_related("machine_type").filter(
        machine_type__expected_litres_per_hour__isnull=False,
    )
    checks = [check_machine(machine, start, now) for machine in machines]
    flagged = [check for check in checks if check.flagged]
    return sorted(flagged, key=lambda check: (-check.excess_cost, check.machine.name, check.machine.pk))


def fill_reason(fill):
    """Why one fill is flagged on its own, or None. Only fills linked to a job with recorded hours are judged."""
    job = fill.job
    norm = fill.machine.machine_type.expected_litres_per_hour
    if job is None or job.hours_worked is None or norm is None:
        return None
    hours = max(ZERO, job.hours_worked)
    allowed = norm * hours * tolerance()
    excess = fill.litres - allowed
    if excess < MIN_EXCESS_LITRES:
        return None
    return (
        f"{plain(fill.litres)} L for a job of {hours.quantize(TENTH)} h; "
        f"the norm allows about {plain(allowed)} L."
    )
