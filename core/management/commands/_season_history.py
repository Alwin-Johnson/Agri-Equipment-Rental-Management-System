"""A season of history for ``seed_season``: rain, jobs, bills, diesel, services, breakdowns and tool rentals.

Planning comes first (slots are placed so that no machine or operator is double-booked, using the project's own
``bookings.travel`` helpers), then meter readings are assigned per machine, then everything is written in time order.
"""
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
import math

from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.utils import timezone

from billing.models import Bill, BillLine, Payment, ToolDepositRefund
from billing.services import BILL_DUE_DAYS
from bookings.models import Assignment, Booking, RainfallReading
from bookings.rain import RAIN_THRESHOLD_MM, season_start
from bookings.travel import distance_km, travel_minutes
from core.models import Farmer, Machine, MachineType, Operator, Village
from operations.models import (
    Breakdown, DieselFill, Job, ServiceLog, SparePart, SparePartUsage, Tool, ToolCheckout,
)

from ._season_common import (
    DIESEL_PRICE_BASE, MARK, at, half, local_date, machine_window, money, set_times, tenth,
)

RAIN_SHORT_VILLAGE = "Barotha"
BAROTHA_TARGET_MM = Decimal("80.0")

ACRES_PER_HOUR = {"tractor": 1.0, "seed-drill": 1.8, "combine": 2.4, "straw-reaper": 2.0}
HOURS_RANGE = {  # low, high, most likely engine hours of one job
    "tractor": (2.0, 8.0, 5.5), "seed-drill": (3.0, 8.0, 6.0), "combine": (4.0, 8.0, 6.5), "straw-reaper": (3.0, 7.0, 5.0),
}
SOURCES = (
    (Booking.Source.PHONE_CALL, 25), (Booking.Source.WALK_IN, 20), (Booking.Source.MISSED_CALL, 15),
    (Booking.Source.TELEGRAM_BUTTONS, 25), (Booking.Source.TELEGRAM_VOICE, 15),
)
DISPUTE_REASONS = (
    "Farmer says the machine worked fewer hours than billed.",
    "Farmer says the field is smaller than the acres recorded.",
    "Machine reached late; farmer wants a discount.",
    "Farmer says part of the field was left unfinished.",
)
CONFIRM_VIA = ("OPERATOR_PHONE", "OFFICE")


def activity(code, day, year):
    """Chance that a machine of this type works on ``day``: the farming calendar around Indore."""
    def d(month, number):
        return date(year, month, number)

    if code == "tractor":  # rotavator: pre-sowing in June, field prep for wheat from late October
        if day < d(6, 26):
            return 0.62
        if day < d(7, 12):
            return 0.22
        if day < d(10, 24):
            return 0.05
        if day < d(11, 16):
            return 0.88
        if day < d(12, 8):
            return 0.80
        return 0.70
    if code == "seed-drill":  # soybean after the first rains, wheat in November
        if d(6, 27) <= day <= d(7, 14):
            return 0.70
        if d(11, 1) <= day <= d(11, 5):
            return 0.25
        if d(11, 6) <= day <= d(12, 6):
            return 0.62
        if day >= d(12, 7):
            return 0.45
        return 0.0
    if code == "combine":  # soybean harvest
        if d(10, 6) <= day <= d(10, 31):
            return 0.65
        if d(11, 1) <= day <= d(11, 14):
            return 0.35
        if d(11, 15) <= day <= d(11, 30):
            return 0.15
        return 0.0
    if code == "straw-reaper":  # after the combine
        if d(10, 9) <= day <= d(11, 8):
            return 0.55
        if d(11, 9) <= day <= d(11, 28):
            return 0.30
        return 0.0
    return 0.0


def crop_for(code, day, rng):
    if code == "combine" or code == "straw-reaper":
        return "Soybean"
    if code == "seed-drill":
        return "Soybean" if day.month <= 8 else rng.choice(("Wheat", "Wheat", "Wheat", "Gram"))
    return "Soybean" if day.month <= 8 else rng.choice(("Wheat", "Wheat", "Gram", "Garlic", "Onion"))


@dataclass
class Plan:
    machine: Machine
    companion: Machine | None
    operator: Operator
    farmer: Farmer
    village: Village
    mtype: MachineType
    start: object
    end: object
    travel: int
    engine_hours: Decimal
    area_value: Decimal
    area_unit: str
    crop: str
    source: str
    created_at: object
    assigned_at: object
    dispute: str = ""
    pending: bool = False
    start_meter: Decimal = None
    end_meter: Decimal = None


@dataclass
class CancelledPlan:
    farmer: Farmer
    village: Village
    mtype: MachineType
    created_at: object
    day: date
    area_value: Decimal
    area_unit: str
    reason: str


@dataclass
class Season:
    """The things the live scenarios and the summary need to know about."""
    plans: list = field(default_factory=list)
    cancelled: list = field(default_factory=list)
    cross: dict = field(default_factory=dict)
    bookings: int = 0
    jobs: int = 0
    bills: int = 0
    skipped: int = 0
    services: int = 0
    breakdowns: int = 0
    checkouts: int = 0


# ---------------------------------------------------------------- rain

def seed_rain(today, villages, rng):
    """Daily readings from 1 June up to the last two weeks (seed_demo already wrote those).

    Every village but Barotha crosses 100 mm between 25 June and 8 July. Barotha ends the season at about 80 mm.
    """
    start = season_start(today)
    last = today - timedelta(days=14)
    existing = set(RainfallReading.objects.values_list("village_id", "date"))
    barotha_have = {}
    rows = []
    days = [start + timedelta(days=i) for i in range((last - start).days + 1)]
    for village in villages:
        if village.name == RAIN_SHORT_VILLAGE:
            have = RainfallReading.objects.filter(village=village, date__gte=start).aggregate(t=Sum("mm"))["t"] or Decimal(0)
            barotha_have[village.pk] = have
            series = barotha_series(days, max(Decimal(0), BAROTHA_TARGET_MM - have), rng)
        else:
            series = monsoon_series(days, start, rng)
        for day, mm in zip(days, series, strict=True):
            if (village.pk, day) not in existing:
                rows.append(RainfallReading(village=village, date=day, mm=mm, source=RainfallReading.Source.SIMULATED))
    RainfallReading.objects.bulk_create(rows, batch_size=2000)


def monsoon_series(days, start, rng):
    cross_index = rng.randint(24, 37)  # 25 June to 8 July
    onset = cross_index - rng.randint(6, 9)
    raw = []
    for index, day in enumerate(days):
        if index < onset:
            raw.append(rng.uniform(1, 5) if rng.random() < 0.10 else 0.0)
        elif index < cross_index:
            raw.append(rng.expovariate(1 / 9) if rng.random() < 0.6 else 0.0)
        else:
            raw.append(0.0)
    before = sum(raw[:onset])
    ramp = sum(raw[onset:cross_index])
    if ramp <= 0:
        raw[cross_index - 1] = ramp = 10.0
    target = rng.uniform(84, 95) - before
    scale = max(target, 5.0) / ramp
    for index in range(onset, cross_index):
        raw[index] *= scale
    total = sum(raw[:cross_index])
    raw[cross_index] = max(2.0, 101.0 + rng.uniform(0, 9) - total)
    for index in range(cross_index + 1, len(days)):
        day = days[index]
        if day.month in (7, 8) or (day.month == 6) or (day.month == 9 and day.day <= 25):
            p, mean = 0.45, 11.0
        elif day.month == 9 or (day.month == 10 and day.day <= 10):
            p, mean = 0.08, 6.0
        else:
            p, mean = 0.015, 3.0
        raw[index] = min(75.0, rng.expovariate(1 / mean)) if rng.random() < p else 0.0
    return [Decimal(str(round(value, 1))).quantize(Decimal("0.1")) for value in raw]


def barotha_series(days, target, rng):
    raw = [rng.uniform(1, 8) if rng.random() < 0.11 else 0.0 for _ in days]
    if not any(raw):
        raw[len(raw) // 2] = 5.0
    scale = float(target) / sum(raw) if sum(raw) else 0
    values = [Decimal(str(round(value * scale, 1))).quantize(Decimal("0.1")) for value in raw]
    drift = target - sum(values)
    for index in range(len(values) - 1, -1, -1):
        if values[index] > 0:
            values[index] += drift
            break
    return values


def crossing_dates(villages):
    """``{village id: first date its season rain reached 100 mm}``. Villages that never did are left out."""
    rows = RainfallReading.objects.filter(
        village__in=villages, date__gte=season_start(timezone.localdate()),
    ).order_by("village_id", "date").values_list("village_id", "date", "mm")
    cross, running = {}, defaultdict(Decimal)
    for village_id, day, mm in rows:
        running[village_id] += mm
        if village_id not in cross and running[village_id] >= RAIN_THRESHOLD_MM:
            cross[village_id] = day
    return cross


# ---------------------------------------------------------------- farmers

class FarmerPool:
    """Unlinked farmers by village. Repeat bookings come from farmers already used; some farmers stay unused for the live demos."""

    def __init__(self, farmers, rng, repeat_share):
        self.rng, self.repeat_share = rng, repeat_share
        self.fresh, self.used, self.villages = defaultdict(list), defaultdict(list), {}
        by_village = defaultdict(list)
        for farmer in farmers:
            by_village[farmer.village_id].append(farmer)
            self.villages[farmer.village_id] = farmer.village
        for village_id, rows in by_village.items():
            rng.shuffle(rows)
            self.fresh[village_id] = rows
        self.reserved = defaultdict(int, {village_id: min(14, len(rows) // 3) for village_id, rows in by_village.items()})

    def has(self, village_id):
        return bool(self.fresh[village_id] or self.used[village_id])

    def pick(self, village_id):
        fresh, used = self.fresh[village_id], self.used[village_id]
        can_open_new = len(fresh) > self.reserved[village_id]
        if used and (not can_open_new or self.rng.random() < self.repeat_share):
            return self.rng.choice(used)
        if can_open_new:
            farmer = fresh.pop()
            used.append(farmer)
            return farmer
        return None

    def spare(self, village_id):
        """Farmers in this village never used by the history."""
        return list(self.fresh[village_id])


# ---------------------------------------------------------------- planning

class Planner:
    def __init__(self, ctx):
        self.ctx = ctx
        self.rng = ctx.rng
        self._nearest = {}

    def nearest(self, village):
        if village.pk not in self._nearest:
            others = [v for v in self.ctx.villages if v.pk != village.pk and v.lat is not None]
            others.sort(key=lambda other: distance_km(village, other) or Decimal(9999))
            self._nearest[village.pk] = others[:10]
        return self._nearest[village.pk]

    def pick_village(self, previous, code, day):
        ctx, rng = self.ctx, self.rng
        usable = ctx.usable_villages(code, day)
        if not usable:
            return None
        if previous is not None and rng.random() < 0.65:
            near = [v for v in self.nearest(previous) if v.pk in usable]
            if near:
                return rng.choice(near)
        choices = [village for village in ctx.villages if village.pk in usable and village.pk != getattr(previous, "pk", None)]
        return rng.choice(choices) if choices else None

    def pick_operator(self, code_type, start, end, preferred, day, excluded):
        ctx, rng = self.ctx, self.rng
        hours = (end - start).total_seconds() / 3600
        free = [
            o for o in ctx.operators_for[code_type.pk]
            if o.pk not in excluded and ctx.busy.operator_free(o.pk, start, end)
            and ctx.busy.operator_hours[(o.pk, day)] + hours <= 13.0
        ]
        if not free:
            return None
        if preferred is not None and preferred in free:
            return preferred
        tractor_id = ctx.tractor_type_id
        # Keep tractor-qualified operators for tractor work: other jobs take someone else first when they can.
        free.sort(key=lambda o: (
            code_type.pk != tractor_id and o.pk in ctx.tractor_operator_ids, ctx.busy.operator_hours[(o.pk, day)],
        ))
        return free[0] if rng.random() < 0.6 else rng.choice(free[: max(1, len(free) // 2 + 1)])

    def pick_companion(self, machine, start, end, travel, day):
        ws, we = machine_window(start, end, travel)
        tractors = [t for t in self.ctx.tractors if t.pk != machine.pk and not self.ctx.blocked(t, day)]
        self.rng.shuffle(tractors)
        return next((t for t in tractors if self.ctx.busy.machine_free(t.pk, ws, we)), None)

    def plan_machine_day(self, machine, day, last_end_limit, excluded_operators):
        ctx, rng = self.ctx, self.rng
        code = machine.machine_type.code
        mtype = machine.machine_type
        cursor = at(day, 6) + timedelta(minutes=rng.choice((0, 0, 15, 30, 45, 60)))
        previous = machine.base_village
        operator = None
        plans = []
        for _ in range(rng.choice((2, 2, 3, 3, 3))):
            village = self.pick_village(previous, code, day)
            if village is None:
                break
            travel = travel_minutes(previous, village) if previous else 15
            travel = 15 if travel is None else travel
            low, high, mode = HOURS_RANGE.get(code, (2.0, 6.0, 4.0))
            hours = tenth(rng.triangular(low, high, mode))
            slot_minutes = int(round(float(hours) * 60)) + rng.choice((0, 10, 20, 30))
            slot_minutes = int(math.ceil(slot_minutes / 5) * 5)
            placed = None
            for attempt in range(14):
                start = cursor + timedelta(minutes=travel + 30 * attempt)
                room = int((last_end_limit - start).total_seconds() // 60)
                if room < 130:
                    break
                length = min(slot_minutes, room // 5 * 5)  # a job that would run past closing is shortened to fit
                end = start + timedelta(minutes=length)
                window_start, window_end = machine_window(start, end, travel)
                if not ctx.busy.machine_free(machine.pk, window_start, window_end):
                    continue
                companion = None
                if mtype.requires_machine_type_id:
                    companion = self.pick_companion(machine, start, end, travel, day)
                    if companion is None:
                        continue
                op = self.pick_operator(mtype, start, end, operator, day, excluded_operators)
                if op is None:
                    continue
                placed = (start, end, companion, op, length)
                break
            if placed is None:
                break
            start, end, companion, operator, length = placed
            hours = min(hours, tenth(length / 60 - 0.1))
            farmer = ctx.pool.pick(village.pk)
            if farmer is None:
                break
            plan = self.make_plan(machine, companion, operator, farmer, village, mtype, start, end, travel, hours, day, code)
            ctx.busy.reserve((machine.pk, companion.pk if companion else None, operator.pk, start, end, travel))
            plans.append(plan)
            cursor, previous = end, village
        return plans

    def make_plan(self, machine, companion, operator, farmer, village, mtype, start, end, travel, hours, day, code):
        rng, ctx = self.rng, self.ctx
        acres = float(hours) * ACRES_PER_HOUR.get(code, 1.0) * rng.uniform(0.92, 1.08)
        if rng.random() < 0.45:
            unit, value = Booking.AreaUnit.BIGHA, half(acres / float(village.district.bigha_to_acre))
        else:
            unit, value = Booking.AreaUnit.ACRE, half(acres)
        lead = rng.triangular(1.0, 10.0, 3.5)
        created = start - timedelta(days=lead)
        created = created.replace(hour=rng.randint(8, 19), minute=rng.randint(0, 59), second=0, microsecond=0)
        if (start - created).days < 1:
            created -= timedelta(days=1)
        lead_days = (start - created).total_seconds() / 86400
        assigned = created + timedelta(days=lead_days * rng.uniform(0.3, 0.85))
        source = rng.choices([s for s, _ in SOURCES], [w for _, w in SOURCES])[0]
        dispute = rng.choice(DISPUTE_REASONS) if rng.random() < 0.014 else ""
        pending = not dispute and (ctx.now - end) < timedelta(hours=30) and rng.random() < 0.6
        return Plan(
            machine, companion, operator, farmer, village, mtype, start, end, travel, hours, value, unit,
            crop_for(code, day, rng), source, created, assigned, dispute, pending,
        )


def plan_history(ctx, first_day, last_day):
    planner = Planner(ctx)
    rng = ctx.rng
    plans = []
    order_rank = {"seed-drill": 0, "tractor": 1, "combine": 2, "straw-reaper": 3}
    day = first_day
    while day <= last_day:
        today_run = day == ctx.today
        machines = sorted(
            ctx.machines, key=lambda m: (order_rank.get(m.machine_type.code, 4), rng.random()),
        )
        for machine in machines:
            code = machine.machine_type.code
            if ctx.blocked(machine, day):
                continue
            if today_run and (code not in ("tractor", "seed-drill") or machine.pk in ctx.keep_clear_today):
                continue
            chance = 0.85 if today_run else activity(code, day, ctx.year)
            if chance and rng.random() >= min(1.0, chance * ctx.factor[machine.pk]):
                continue
            if not chance:
                continue
            limit = at(day, 12) if today_run else at(day, 20)
            excluded = ctx.protected_operators if today_run else set()
            plans.extend(planner.plan_machine_day(machine, day, limit, excluded))
        day += timedelta(days=1)
    cancelled = plan_cancelled(ctx, plans)
    return plans, cancelled


def plan_cancelled(ctx, plans):
    """A few bookings the farmer cancelled, for the cancellation rate. No assignment, never scheduled."""
    rng, rows = ctx.rng, []
    for _ in range(max(2, len(plans) // 40)):
        base = rng.choice(plans) if plans else None
        if base is None:
            break
        village = base.village
        farmer = ctx.pool.pick(village.pk) or base.farmer
        created = base.created_at
        value = half(rng.uniform(3, 12))
        rows.append(CancelledPlan(
            farmer, village, base.mtype, created, local_date(base.start), value, Booking.AreaUnit.ACRE,
            rng.choice(("Rain stopped work in the field.", "Farmer arranged another machine.", "Field not ready.")),
        ))
    return rows


# ---------------------------------------------------------------- meters, services

def assign_meters(ctx, plans):
    """Hour-meter readings that only go up for each machine. Returns ``{machine id: (first meter, last meter)}``."""
    by_machine = defaultdict(list)
    for plan in plans:
        by_machine[plan.machine.pk].append(plan)
    ranges = {}
    rng = ctx.rng
    for machine_id, rows in by_machine.items():
        rows.sort(key=lambda plan: plan.start)
        machine = ctx.machine_by_id[machine_id]
        anchor = ctx.first_existing_meter.get(machine_id)
        if anchor is None:
            cursor = machine.engine_hours
            for plan in rows:
                plan.start_meter = cursor + tenth(rng.uniform(0.0, 0.4))
                plan.end_meter = plan.start_meter + plan.engine_hours
                cursor = plan.end_meter
        else:
            cursor = anchor - Decimal("0.5")
            for plan in reversed(rows):
                plan.end_meter = cursor
                plan.start_meter = cursor - plan.engine_hours
                cursor = plan.start_meter - tenth(rng.uniform(0.0, 0.4))
        ranges[machine_id] = (rows[0].start_meter, rows[-1].end_meter)
    return ranges


def service_plan(ctx, plans):
    """Service logs at sensible engine-hour intervals; sets each machine's final last-service reading.

    Returns ``(logs, last_service)`` where logs are ``(machine, done_on, meter)``.
    """
    rng = ctx.rng
    logs, last_service = [], {}
    by_machine = defaultdict(list)
    for plan in plans:
        by_machine[plan.machine.pk].append(plan)
    for machine_id, rows in by_machine.items():
        rows.sort(key=lambda plan: plan.start)
        machine = ctx.machine_by_id[machine_id]
        interval = machine.machine_type.service_interval_hours
        if ctx.first_existing_meter.get(machine_id) is not None:
            # The meter runs up to a reading that already has its own service log. Go back in steps of the interval.
            known = machine.last_service_engine_hours
            meter = known - interval
            while meter >= rows[0].start_meter:
                job = next((p for p in rows if p.start_meter >= meter), None)
                if job is not None:
                    logs.append((machine, local_date(job.start) - timedelta(days=1), meter))
                meter -= interval
            continue
        last = machine.last_service_engine_hours
        for plan in rows:
            trigger = interval - rng.randint(15, 45)
            if plan.start_meter - last >= trigger:
                logs.append((machine, local_date(plan.start) - timedelta(days=1), plan.start_meter))
                last = plan.start_meter
        last_service[machine_id] = last
    return logs, last_service


# ---------------------------------------------------------------- writing

def bill_outcome(ctx, issued_on, ended_at):
    """``(kind, due date, mandi flag, latest payment time)`` for one job bill. Kind is paid, partly, unpaid, overdue or mandi."""
    rng, today = ctx.rng, ctx.today
    due = issued_on + timedelta(days=BILL_DUE_DAYS)
    age = (today - issued_on).days
    roll = rng.random()
    if age <= 6:
        kind = "paid" if roll < 0.30 else "partly" if roll < 0.40 else "unpaid"
    elif issued_on >= date(ctx.year, 10, 25):
        kind = "paid" if roll < 0.40 else "partly" if roll < 0.54 else "overdue" if roll < 0.76 else "mandi"
    else:
        kind = "paid" if roll < 0.68 else "partly" if roll < 0.82 else "overdue"
    mandi = kind == "mandi"
    if mandi:
        due = date(ctx.year + 1, 4, 20)  # after the wheat mandi
    horizon = ctx.now - timedelta(minutes=10)
    if kind in ("paid", "partly") and ended_at + timedelta(minutes=30) > horizon:
        kind = "unpaid"
    return kind, due, mandi, horizon


def payment_rows(ctx, kind, total, ended_at, horizon, index):
    rng = ctx.rng
    if kind in ("unpaid", "overdue", "mandi"):
        return Bill.Status.ISSUED, []
    paid_at = ended_at + timedelta(hours=rng.uniform(0.5, 24 * rng.choice((1, 2, 4, 8, 14))))
    paid_at = min(paid_at, horizon)
    method = Payment.Method.CASH if rng.random() < 0.55 else Payment.Method.UPI
    ref = (lambda n: f"CASH-SEASON-{n:05d}" if method == Payment.Method.CASH else f"UPI-SEASON-{n:05d}")
    if kind == "paid":
        if total >= Decimal("8000") and rng.random() < 0.25:  # an advance, then the rest
            first = money(round(float(total) * rng.uniform(0.3, 0.6) / 100) * 100)
            second_at = min(paid_at + timedelta(days=rng.randint(3, 20)), horizon)
            return Bill.Status.PAID, [
                (first, method, paid_at, ref(index)), (total - first, Payment.Method.UPI, second_at, f"UPI-SEASON-{index:05d}B"),
            ]
        return Bill.Status.PAID, [(total, method, paid_at, ref(index))]
    part = money(round(float(total) * rng.uniform(0.3, 0.7) / 10) * 10)
    part = min(part, total - Decimal("10"))
    return Bill.Status.PARTLY_PAID, [(part, method, paid_at, ref(index))]


def write_plan(ctx, plan, index, summary):
    """Everything for one completed job, in its own savepoint. Returns True when it was written."""
    rng = ctx.rng
    try:
        with transaction.atomic():
            booking = Booking.objects.create(
                farmer=plan.farmer, village=plan.village, machine_type=plan.mtype,
                preferred_from=max(local_date(plan.created_at) + timedelta(days=1), local_date(plan.start) - timedelta(days=rng.randint(0, 2))),
                preferred_to=local_date(plan.start) + timedelta(days=rng.randint(1, 4)),
                area_value=plan.area_value, area_unit=plan.area_unit, source=plan.source,
                status=Booking.Status.COMPLETED, crop=plan.crop,
                notes=f"{MARK} history" + (" Call before leaving for the field." if rng.random() < 0.08 else ""),
            )
            set_times(Booking, booking.pk, created_at=plan.created_at, updated_at=plan.end)
            assignment = Assignment.objects.create(
                booking=booking, machine=plan.machine, companion_machine=plan.companion, operator=plan.operator,
                slot=(plan.start, plan.end), travel_minutes=plan.travel,
            )
            set_times(Assignment, assignment.pk, created_at=plan.assigned_at)
            started = plan.start + timedelta(minutes=rng.randint(0, 6))
            ended = plan.end - timedelta(minutes=rng.randint(0, 6))
            confirmation = Job.FarmerConfirmation.CONFIRMED
            confirmed_at = ended + timedelta(hours=rng.uniform(0.5, 20))
            if plan.dispute:
                confirmation = Job.FarmerConfirmation.DISPUTED
            elif plan.pending:
                confirmation, confirmed_at = Job.FarmerConfirmation.PENDING, None
            job = Job.objects.create(
                assignment=assignment, started_at=started, ended_at=ended,
                start_hour_meter=plan.start_meter, end_hour_meter=plan.end_meter,
                acres_covered=booking.area_acres, farmer_confirmation=confirmation,
                confirmed_at=min(confirmed_at, ctx.now) if confirmed_at else None,
                confirmed_via=rng.choice(CONFIRM_VIA) if confirmed_at else "",
                notes=f"{MARK} Farmer disputed: {plan.dispute}" if plan.dispute else "",
            )
            norm = plan.mtype.expected_litres_per_hour or Decimal("5")
            litres = (norm * plan.engine_hours * Decimal(str(round(rng.uniform(0.9, 1.1), 3)))).quantize(Decimal("0.01"))
            price = DIESEL_PRICE_BASE + Decimal(str(round(rng.uniform(0, 4) + (started.month - 6) * 0.3, 2)))
            DieselFill.objects.create(machine=plan.machine, job=job, litres=litres, cost=money(litres * price), filled_at=started)
            write_bill(ctx, job, booking, plan, ended, index)
    except IntegrityError:
        summary.skipped += 1
        return False
    summary.bookings += 1
    summary.jobs += 1
    return True


def write_bill(ctx, job, booking, plan, ended, index):
    rng = ctx.rng
    hourly = plan.mtype.billing_unit == MachineType.BillingUnit.HOUR
    quantity = job.hours_worked if hourly else job.acres_covered
    total = money(quantity * plan.mtype.rate)
    issued_on = local_date(ended)
    open_dispute = bool(plan.dispute) and (ctx.today - issued_on).days < 25
    if open_dispute:
        status, due, mandi, rows = Bill.Status.ISSUED, issued_on + timedelta(days=BILL_DUE_DAYS), False, []
    else:
        kind, due, mandi, horizon = bill_outcome(ctx, issued_on, ended)
        status, rows = payment_rows(ctx, kind, total, ended, horizon, index)
    bill = Bill.objects.create(
        farmer=booking.farmer, issued_on=issued_on, due_date=due, status=status, pay_after_mandi=mandi,
    )
    BillLine.objects.create(
        bill=bill, job=job, description=f"{plan.mtype.name} hire", quantity=quantity,
        unit=BillLine.Unit.HOUR if hourly else BillLine.Unit.ACRE, rate=plan.mtype.rate,
    )
    for amount, method, paid_at, reference in rows:
        Payment.objects.create(bill=bill, amount=amount, method=method, paid_at=paid_at, reference=reference)
    if plan.dispute and not open_dispute:
        Bill.objects.filter(pk=bill.pk).update(
            dispute_resolved_at=min(ended + timedelta(days=rng.randint(2, 8)), ctx.now),
            dispute_note=f"{MARK} Settled at the office: the hour-meter photo and the operator's log were checked with the farmer.",
        )


def write_cancelled(ctx, row):
    booking = Booking.objects.create(
        farmer=row.farmer, village=row.village, machine_type=row.mtype,
        preferred_from=row.day - timedelta(days=1), preferred_to=row.day + timedelta(days=2),
        area_value=row.area_value, area_unit=row.area_unit, source=ctx.rng.choice(Booking.Source.values),
        status=Booking.Status.CANCELLED, notes=f"{MARK} Cancelled: {row.reason}",
    )
    set_times(Booking, booking.pk, created_at=row.created_at, updated_at=row.created_at + timedelta(days=1))
    return booking


def write_services(ctx, logs, summary):
    rng = ctx.rng
    parts = {part.name: part for part in SparePart.objects.filter(name__in=("Engine oil filter", "Hydraulic hose", "Rotavator blade set"))}
    for index, (machine, done_on, meter) in enumerate(sorted(logs, key=lambda row: row[1])):
        log = ServiceLog.objects.create(
            machine=machine, done_on=done_on, engine_hours_at_service=meter, cost=money(2400 + rng.randint(0, 24) * 100),
            notes=f"{MARK} Changed engine oil and filters, greased the joints.",
        )
        summary.services += 1
        part = parts.get("Engine oil filter")
        if part is not None and index % 3 == 0:
            SparePartUsage.objects.create(
                spare_part=part, machine=machine, quantity=1, service_log=log, used_at=at(done_on, 11),
            )


BREAKDOWNS = (  # machine name, first day (month, day), days down, what happened
    ("Tractor 5", (6, 12), 2, "Hydraulic hose burst while lifting the rotavator."),
    ("Seed drill 3", (7, 6), 2, "Chain snapped on the seed drill and two seed tubes were clogged."),
    ("Combine 2", (10, 16), 3, "Cutter bar bent on a stone; welded and straightened."),
)


def breakdown_windows(ctx):
    rows = []
    for name, (month, day), length, text in BREAKDOWNS:
        machine = ctx.machine_by_name.get(name)
        if machine is not None:
            start = date(ctx.year, month, day)
            rows.append((machine, start, start + timedelta(days=length), text))
    return rows


def write_breakdowns(ctx, windows, summary):
    rng = ctx.rng
    for machine, start, end, text in windows:
        capable = [o for o in ctx.operators_for[machine.machine_type_id]]
        parts = SparePart.objects.filter(name="Hydraulic hose").first()
        breakdown = Breakdown.objects.create(
            machine=machine, reported_by=rng.choice(capable) if capable else None,
            reported_at=at(start, 10, rng.randint(0, 50)), description=f"{MARK} {text}",
            resolved_at=at(end, 17, rng.randint(0, 50)),
        )
        if parts is not None and "hose" in text:
            SparePartUsage.objects.create(spare_part=parts, machine=machine, quantity=1, breakdown=breakdown, used_at=at(end, 15))
        summary.breakdowns += 1


# ---------------------------------------------------------------- tools

TOOL_SPECS = (
    ("Knapsack sprayer A", Tool.Kind.SPRAYER, "300.00", "1000.00"),
    ("Knapsack sprayer B", Tool.Kind.SPRAYER, "300.00", "1000.00"),
    ("Power sprayer C", Tool.Kind.SPRAYER, "450.00", "1500.00"),
    ("Power sprayer D", Tool.Kind.SPRAYER, "450.00", "1500.00"),
    ("Diesel pump P1", Tool.Kind.PUMP, "400.00", "1500.00"),
    ("Diesel pump P2", Tool.Kind.PUMP, "400.00", "1500.00"),
    ("Electric pump P3", Tool.Kind.PUMP, "350.00", "1200.00"),
)


def seed_tools(ctx):
    return [Tool.objects.create(name=name, kind=kind, daily_rate=Decimal(rate), deposit=Decimal(deposit)) for name, kind, rate, deposit in TOOL_SPECS]


def tool_history_plan(ctx, tools, farmers_by_pk):
    """August whitefly season: sprayers and pumps checked out for 1-5 days. One damaged return."""
    rng = ctx.rng
    start_day = date(ctx.year, 8, 1)
    free_after = {tool.pk: at(start_day, 8) for tool in tools}
    events = []
    farmers = list(ctx.tool_farmers)
    damaged_index = 11
    for number in range(30):
        tool = rng.choice(tools)
        out_day = start_day + timedelta(days=int(number * 29 / 29 + rng.uniform(-0.4, 0.4)))
        out_at = max(at(max(out_day, start_day), rng.randint(8, 16), rng.randint(0, 59)), free_after[tool.pk] + timedelta(hours=1))
        days = rng.choice((1, 2, 2, 3, 3, 4, 5))
        due_back = local_date(out_at) + timedelta(days=days - 1)
        roll = rng.random()
        late = rng.choice((1, 2, 3, 4)) if roll < 0.2 else 0
        return_day = due_back + timedelta(days=late)
        returned = at(return_day, rng.randint(9, 18), rng.randint(0, 59))
        if returned > ctx.now - timedelta(days=20):
            continue
        events.append({
            "tool": tool, "farmer": rng.choice(farmers), "out": out_at, "due": due_back, "returned": returned,
            "damaged": number == damaged_index, "unpaid": rng.random() < 0.08,
        })
        free_after[tool.pk] = returned
    return sorted(events, key=lambda event: event["returned"])


def write_tool_event(ctx, event, index, summary):
    """Check-out and return as the app records them: rate and deposit at check-out, late fee, deductions, refund rows, bill."""
    tool, farmer = event["tool"], event["farmer"]
    returned = event["returned"]
    return_day = local_date(returned)
    checkout_day = local_date(event["out"])
    rental_days = max(1, (return_day - checkout_day).days + 1)
    overdue_days = max(0, (return_day - event["due"]).days)
    rate = tool.daily_rate
    rental_amount, late_amount = money(rental_days * rate), money(overdue_days * rate)
    damage = money(Decimal("400")) if event["damaged"] else Decimal("0.00")
    refundable = tool.deposit - damage
    checkout = ToolCheckout.objects.create(
        tool=tool, farmer=farmer, checked_out_at=event["out"], due_back=event["due"],
        daily_rate_at_checkout=rate, returned_at=returned, deposit_collected=tool.deposit,
        condition_out=f"{MARK} Checked before hand-over.",
        condition_in=f"{MARK} Nozzle broken, tank cracked." if damage else f"{MARK} Returned clean.",
        late_fee=late_amount, damage_deduction=damage,
    )
    refunded = Decimal("0.00")
    refunds = []
    if refundable > 0:
        if index % 9 == 4:  # partial refund now, the rest still with the shop
            refunds.append((money(refundable / 2), ToolDepositRefund.Method.CASH))
        elif index % 5 == 2:  # two part payments
            first = money(refundable / 2)
            refunds.append((first, ToolDepositRefund.Method.CASH))
            refunds.append((refundable - first, ToolDepositRefund.Method.UPI))
        else:
            refunds.append((refundable, ToolDepositRefund.Method.UPI if index % 2 else ToolDepositRefund.Method.CASH))
    for number, (amount, method) in enumerate(refunds):
        ToolDepositRefund.objects.create(
            checkout=checkout, amount=amount, method=method, refunded_at=returned + timedelta(minutes=10 * number),
            reference=f"{method}-REFUND-SEASON-{index:03d}",
        )
        refunded += amount
    ToolCheckout.objects.filter(pk=checkout.pk).update(deposit_refunded=refunded)
    Tool.objects.filter(pk=tool.pk).update(status=Tool.Status.REPAIR if damage else Tool.Status.AVAILABLE)

    unpaid = event["unpaid"] and not damage
    bill = Bill.objects.create(
        farmer=farmer, issued_on=return_day, due_date=return_day + timedelta(days=BILL_DUE_DAYS),
        status=Bill.Status.ISSUED if unpaid else Bill.Status.PAID,
    )
    BillLine.objects.create(bill=bill, tool_checkout=checkout, description=f"{tool.name} rental", quantity=Decimal(rental_days), unit=BillLine.Unit.DAY, rate=rate)
    if late_amount > 0:
        BillLine.objects.create(bill=bill, tool_checkout=checkout, description="Late return charge", quantity=Decimal(1), unit=BillLine.Unit.FLAT, rate=late_amount)
    if damage > 0:
        BillLine.objects.create(bill=bill, tool_checkout=checkout, description="Damage charge (withheld from deposit)", quantity=Decimal(1), unit=BillLine.Unit.FLAT, rate=damage)
        Payment.objects.create(bill=bill, amount=damage, method=Payment.Method.CASH, paid_at=returned, reference=f"Withheld from tool deposit #{checkout.pk}")
    cash_due = rental_amount + late_amount
    if not unpaid:
        Payment.objects.create(
            bill=bill, amount=cash_due, method=Payment.Method.CASH if index % 3 else Payment.Method.UPI,
            paid_at=returned, reference=f"TOOL-SEASON-{index:03d}",
        )
    summary.checkouts += 1
    summary.bills += 1
