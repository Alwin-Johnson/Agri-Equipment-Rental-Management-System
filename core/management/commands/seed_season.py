import math
import random
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.utils import timezone

from bookings.models import Booking
from bookings.rain import season_start
from core.models import Farmer, Machine, MachineType, Operator, Village
from operations.models import DieselFill, Job, SparePart

from . import _season_history as history
from ._season_common import MARK, Busy, at, local_date
from ._season_live import Live

PARTS = (  # name, stock now, warn below
    ("Engine oil filter", 9, 6), ("Hydraulic hose", 3, 2), ("Rotavator blade set", 10, 4),
)
OVERDUE_BY_HOURS = 80
REPEAT_SHARE = 0.09


class Command(BaseCommand):
    help = (
        "Add a season of history (1 June to yesterday) and ready-made live demo scenarios on top of seed_demo. "
        "Idempotent: a second run does nothing. Never sends a message."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--scale", type=float, default=1.0,
            help="Share of the season to generate, counted back from yesterday (0.1 is about three weeks). Default 1.",
        )

    @transaction.atomic
    def handle(self, *args, **options):
        scale = options["scale"]
        if not 0 < scale <= 1:
            raise CommandError("--scale must be above 0 and at most 1.")
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(hashtext('khetsaathi.seed_season'))")
        if Booking.objects.filter(notes__startswith=MARK).exists():
            self.stdout.write("Season data already exists.")
            return

        ctx = self.build_context(scale)
        summary = history.Season()
        sheet = []

        villages = list(ctx.villages)
        history.seed_rain(ctx.today, villages, ctx.rng)
        ctx.cross = history.crossing_dates(villages)
        ctx.busy.load(at(season_start(ctx.today), 0))

        first_day = self.first_day(ctx, scale)
        plans, cancelled = history.plan_history(ctx, first_day, ctx.today)
        meter_range = history.assign_meters(ctx, plans)
        logs, last_service = history.service_plan(ctx, plans)
        self.park_overdue_tractor(ctx, meter_range, last_service, logs)

        for name, stock, minimum in PARTS:
            SparePart.objects.get_or_create(name=name, defaults={"stock_qty": stock, "min_qty": minimum})
        tools = history.seed_tools(ctx)
        events = [(plan.end, 0, plan) for plan in plans]
        events += [(row.created_at, 1, row) for row in cancelled]
        events += [(event["returned"], 2, event) for event in history.tool_history_plan(ctx, tools, None)]
        events.sort(key=lambda item: (item[0], item[1]))
        for index, (_, kind, item) in enumerate(events, start=1):
            if kind == 0:
                if history.write_plan(ctx, item, index, summary):
                    summary.bills += 1
            elif kind == 1:
                history.write_cancelled(ctx, item)
                summary.bookings += 1
            else:
                history.write_tool_event(ctx, item, index, summary)

        self.update_machines(ctx, meter_range, last_service)
        history.write_services(ctx, logs, summary)
        history.write_breakdowns(ctx, ctx.breakdowns, summary)

        live = Live(ctx, sheet)
        live.overdue_machine = ctx.overdue_machine
        live.refresh()
        live.run()

        self.report(ctx, summary, sheet, first_day)

    # ------------------------------------------------------------------

    def build_context(self, scale):
        today = timezone.localdate()
        machines = list(Machine.objects.exclude(status=Machine.Status.RETIRED).select_related("machine_type", "base_village").order_by("pk"))
        if not machines:
            raise CommandError("No machines found. Run seed_demo first.")
        needed = {"tractor", "seed-drill", "combine", "straw-reaper"}
        have = {m.machine_type.code for m in machines}
        if needed - have:
            raise CommandError(f"seed_season needs machines of types {sorted(needed - have)}. Run seed_demo first.")
        farmers = list(Farmer.objects.filter(telegram_chat_id__isnull=True).select_related("village__district"))
        if len(farmers) < 200:
            raise CommandError("seed_season needs the seeded farmers (1,200 of them). Run seed_demo first.")
        rng = random.Random(20261220)
        operators = list(Operator.objects.filter(is_active=True).prefetch_related("can_operate").order_by("pk"))
        operators_for = defaultdict(list)
        for operator in operators:
            for machine_type in operator.can_operate.all():
                operators_for[machine_type.pk].append(operator)
        villages = list(Village.objects.select_related("district").filter(lat__isnull=False, lng__isnull=False).order_by("pk"))
        ctx = SimpleNamespace(
            today=today, now=timezone.now(), year=season_start(today).year, rng=rng, busy=Busy(),
            machines=machines, machine_by_id={m.pk: m for m in machines}, machine_by_name={m.name: m for m in machines},
            tractors=[m for m in machines if m.machine_type.code == "tractor"], operators_for=operators_for,
            villages=villages, pool=history.FarmerPool(farmers, rng, REPEAT_SHARE), cross={},
            factor={m.pk: rng.uniform(0.75, 1.1) for m in machines}, keep_clear_today=set(),
            protected_operators={o.pk for o in Operator.objects.filter(user__isnull=False)},
            tool_farmers=rng.sample(farmers, 60), breakdowns=[], overdue_machine=None,
            first_existing_meter={}, blackout_from={},
        )
        tractor_type = MachineType.objects.get(code="tractor")
        ctx.tractor_type_id = tractor_type.pk
        ctx.tractor_operator_ids = {o.pk for o in operators_for[tractor_type.pk]}
        ctx.usable_villages = lambda code, day: self.usable_villages(ctx, code, day)
        ctx.blocked = lambda machine, day: self.blocked(ctx, machine, day)
        self.find_existing_work(ctx)
        ctx.breakdowns = history.breakdown_windows(ctx)
        return ctx

    @staticmethod
    def usable_villages(ctx, code, day):
        rows = set()
        for village in ctx.villages:
            fresh, used = ctx.pool.fresh[village.pk], ctx.pool.used[village.pk]
            if not used and len(fresh) <= ctx.pool.reserved[village.pk]:
                continue
            if code == "seed-drill":
                crossed = ctx.cross.get(village.pk)
                if crossed is None or crossed > day:
                    continue
            rows.add(village.pk)
        return rows

    @staticmethod
    def blocked(ctx, machine, day):
        if day >= ctx.blackout_from.get(machine.pk, day + timedelta(days=1)):
            return True
        if machine.status != Machine.Status.AVAILABLE and day >= ctx.today - timedelta(days=4):
            return True
        return any(m.pk == machine.pk and start <= day <= end for m, start, end, _ in ctx.breakdowns)

    @staticmethod
    def find_existing_work(ctx):
        """Machines that already have jobs or diesel fills near today keep their recent days clear.

        That keeps seed_demo's own diesel-check scenario as it was, and keeps each machine's meter readings
        in date order (this command's readings run up to the first reading seed_demo wrote).
        """
        week = ctx.today - timedelta(days=8)
        for machine_id, started, meter in Job.objects.filter(assignment__is_active=True).values_list(
            "assignment__machine_id", "assignment__slot", "start_hour_meter",
        ):
            if meter is None or started.lower is None:
                continue
            day = local_date(started.lower)
            ctx.blackout_from[machine_id] = min(ctx.blackout_from.get(machine_id, week), day, week)
            known = ctx.first_existing_meter.get(machine_id)
            ctx.first_existing_meter[machine_id] = meter if known is None else min(known, meter)
        recent = timezone.now() - timedelta(days=9)
        for machine_id in DieselFill.objects.filter(filled_at__gte=recent).values_list("machine_id", flat=True):
            ctx.blackout_from[machine_id] = min(ctx.blackout_from.get(machine_id, week), week)

    @staticmethod
    def first_day(ctx, scale):
        start = season_start(ctx.today)
        yesterday = ctx.today - timedelta(days=1)
        span = (yesterday - start).days + 1
        return max(start, yesterday - timedelta(days=math.ceil(scale * span) - 1))

    def park_overdue_tractor(self, ctx, meter_range, last_service, logs):
        """DEMO 8: one tractor ends the season about 80 engine hours past its service."""
        candidates = [
            m for m in ctx.tractors
            if m.pk not in ctx.first_existing_meter and m.status == Machine.Status.AVAILABLE
            and m.pk not in ctx.blackout_from
        ]
        if not candidates:
            return
        machine = next((m for m in candidates if m.name == "Tractor 7"), candidates[-1])
        ctx.overdue_machine = machine
        end = meter_range[machine.pk][1] if machine.pk in meter_range else machine.engine_hours
        interval = machine.machine_type.service_interval_hours
        target = max(Decimal(0), end - interval - OVERDUE_BY_HOURS)
        last_service[machine.pk] = target
        logs[:] = [row for row in logs if not (row[0].pk == machine.pk and row[2] > target)]

    def update_machines(self, ctx, meter_range, last_service):
        for machine_id, (_, end) in meter_range.items():
            machine = ctx.machine_by_id[machine_id]
            engine = max(machine.engine_hours, end)
            values = {"engine_hours": engine}
            if machine_id in last_service:
                values["last_service_engine_hours"] = last_service[machine_id]
            Machine.objects.filter(pk=machine_id).update(**values)
        # seed_demo's own diesel-check job can end above its machine's meter. Keep the meter at or above every reading.
        for machine in Machine.objects.all():
            top = (
                Job.objects.filter(assignment__machine=machine, end_hour_meter__isnull=False)
                .order_by("-end_hour_meter").values_list("end_hour_meter", flat=True).first()
            )
            if top is not None and top > machine.engine_hours:
                Machine.objects.filter(pk=machine.pk).update(engine_hours=top)
        ctx.machine_by_id = {m.pk: m for m in Machine.objects.select_related("machine_type", "base_village")}

    # ------------------------------------------------------------------

    def report(self, ctx, summary, sheet, first_day):
        from billing.models import Bill

        completed = Booking.objects.filter(status=Booking.Status.COMPLETED, notes__startswith=f"{MARK} history")
        repeat = self.repeat_share()
        villages = len(set(Bill.objects.filter(lines__job__isnull=False, farmer__village__isnull=False).values_list("farmer__village_id", flat=True)))
        for line in sheet:
            self.stdout.write(line)
        self.stdout.write("")
        self.stdout.write(self.style.SUCCESS(
            f"Season data ready ({first_day} to {ctx.today}): {Booking.objects.filter(notes__startswith=MARK).count()} bookings "
            f"({completed.count()} completed history), {Job.objects.filter(assignment__booking__notes__startswith=MARK).count()} jobs, "
            f"{Bill.objects.count()} bills in the database, {villages} villages billed, "
            f"{summary.services} services, {summary.breakdowns} breakdowns, {summary.checkouts} tool checkouts, "
            f"repeat farmers {repeat}%, {summary.skipped} skipped."
        ))

    @staticmethod
    def repeat_share():
        rows = Booking.objects.filter(notes__startswith=MARK).exclude(status=Booking.Status.CANCELLED).values_list("farmer_id", flat=True)
        counts = defaultdict(int)
        for farmer_id in rows:
            counts[farmer_id] += 1
        if not counts:
            return 0
        return round(100 * sum(1 for n in counts.values() if n > 1) / len(counts), 1)
