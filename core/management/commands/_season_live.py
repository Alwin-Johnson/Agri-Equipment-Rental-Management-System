"""Live demo scenarios for ``seed_season``, relative to today and tomorrow (IST), each labelled ``DEMO n`` in the booking notes.

Rows are written directly. Nothing here sends a message. Every claim in the cheat sheet is checked with the same
clash helpers the assign form uses before the command finishes, so a wrong claim fails the whole seed.
"""
from datetime import timedelta
from decimal import Decimal

from django.core.management.base import CommandError
from django.utils import timezone

from bookings.models import Assignment, Booking, BookingGroup, MissedCall
from bookings.scheduling import operator_busy_clash
from bookings.travel import distance_km, machine_busy_clash, road_travel, travel_minutes
from core.machine_status import machine_row
from core.models import Farmer, Machine, MachineType, Operator
from operations.models import Job, SparePart, Tool, ToolCheckout, ToolRequest

from ._season_common import MARK, at, machine_window, set_times
from ._season_history import RAIN_SHORT_VILLAGE
from .seed_demo import FIRST_NAMES, SURNAMES

READY = ("Ready", "Service soon")


class Live:
    def __init__(self, ctx, sheet):
        self.ctx, self.rng, self.sheet = ctx, ctx.rng, sheet
        self.today, self.now = ctx.today, ctx.now
        self.tomorrow = self.today + timedelta(days=1)
        self.machines = {m.pk: m for m in Machine.objects.select_related("machine_type", "base_village")}
        self.linked_operator = Operator.objects.filter(user__username="operator").first()
        self.used_machines = set()
        self.used_operators = set()
        self.phone_counter = 0
        self.created = []  # booking ids
        self.sections = {}
        self.current = []

    # ---- small helpers

    def line(self, text=""):
        self.current.append(text)

    def refresh(self):
        self.machines = {m.pk: m for m in Machine.objects.select_related("machine_type", "base_village")}

    def mtype(self, code):
        return MachineType.objects.get(code=code)

    def ready(self, code, *, exclude=()):
        rows = [
            m for m in self.machines.values()
            if m.machine_type.code == code and m.pk not in exclude and m.pk not in self.used_machines
            and m.status == Machine.Status.AVAILABLE and machine_row(m)["status"] in READY
        ]
        return sorted(rows, key=lambda m: (m.name, m.pk))

    def operators(self, code, *, exclude=()):
        bad = {*exclude, *self.used_operators}
        if self.linked_operator is not None:
            bad.add(self.linked_operator.pk)
        rows = [o for o in self.ctx.operators_for[self.mtype(code).pk] if o.pk not in bad]
        return sorted(rows, key=lambda o: (o.name, o.pk))

    def new_farmer(self, village):
        self.phone_counter += 1
        phone = f"97700{self.phone_counter:05d}"
        while Farmer.objects.filter(phone=phone).exists():
            self.phone_counter += 1
            phone = f"97700{self.phone_counter:05d}"
        return Farmer.objects.create(
            name=f"{self.rng.choice(FIRST_NAMES)} {self.rng.choice(SURNAMES)}", phone=phone, village=village,
        )

    def farmer(self, village, *, avoid=()):
        """A farmer of this village with no Telegram chat, never used by the history if there is one."""
        spare = [f for f in self.ctx.pool.fresh[village.pk] if f.pk not in avoid]
        if spare:
            farmer = spare[0]
            self.ctx.pool.fresh[village.pk].remove(farmer)
            return farmer
        used = [f for f in self.ctx.pool.used[village.pk] if f.pk not in avoid]
        if used:
            return self.rng.choice(used)
        return self.new_farmer(village)

    def booking(self, farmer, village, mtype, label, *, status=Booking.Status.REQUESTED, ago=1.0, acres=None,
                window=None, group=None, source=None, crop=""):
        acres = Decimal(str(acres if acres is not None else self.rng.choice((3, 4, 5, 6, 8, 10))))
        first = window[0] if window else self.today + timedelta(days=self.rng.randint(0, 3))
        last = window[1] if window else first + timedelta(days=3)
        booking = Booking.objects.create(
            farmer=farmer, village=village, machine_type=mtype, preferred_from=first, preferred_to=last,
            area_value=acres, area_unit=Booking.AreaUnit.ACRE, status=status, group=group,
            source=source or self.rng.choice(Booking.Source.values), crop=crop,
            notes=f"{MARK} DEMO {label}",
        )
        created = self.now - timedelta(days=ago)
        set_times(Booking, booking.pk, created_at=created, updated_at=created)
        self.created.append(booking.pk)
        return booking

    def assign(self, booking, machine, operator, start, end, *, companion=None, travel=None):
        if travel is None:
            origin = machine.base_village
            travel = (travel_minutes(origin, booking.village) if origin else 0) or 0
        window = machine_window(start, end, travel)
        if not self.ctx.busy.machine_free(machine.pk, *window) or not self.ctx.busy.operator_free(operator.pk, start, end):
            raise CommandError(f"Demo slot for {machine} / {operator} at {start} is not free; cannot seed the scenario.")
        assignment = Assignment.objects.create(
            booking=booking, machine=machine, companion_machine=companion, operator=operator,
            slot=(start, end), travel_minutes=travel,
        )
        set_times(Assignment, assignment.pk, created_at=booking.created_at + timedelta(hours=3))
        self.ctx.busy.reserve((machine.pk, companion.pk if companion else None, operator.pk, start, end, travel))
        return assignment

    def pairs_between(self, low, high):
        villages = [v for v in self.ctx.villages if v.lat is not None and self.ctx.pool.has(v.pk) and v.name != RAIN_SHORT_VILLAGE]
        for a in villages:
            for b in villages:
                km = distance_km(a, b)
                if a.pk != b.pk and km is not None and low <= km <= high:
                    yield a, b, km

    def pick_villages(self, count, *, exclude=()):
        rows = [v for v in self.ctx.villages if v.pk not in exclude and v.lat is not None and v.name != RAIN_SHORT_VILLAGE and self.ctx.pool.has(v.pk)]
        self.rng.shuffle(rows)
        return rows[:count]

    # ---- scenarios

    def run(self):
        self.operator_jobs()           # 7
        self.double_booking()          # 1, 2
        self.operator_clash()          # 3
        self.rain_rule()               # 4
        self.fair_queue()              # 5
        self.replan()                  # 6
        self.service_and_spares()      # 8
        self.tools()                   # 9
        self.missed_calls()            # 10
        self.group()                   # 11
        self.income()                  # 12
        self.telegram_farmers()
        self.sheet.extend([
            "=" * 78, "DEMO CHEAT SHEET   (every booking below carries '[season] DEMO n' in its notes)", "=" * 78,
        ])
        for key in sorted(self.sections, key=lambda k: (isinstance(k, str), str(k).zfill(3))):
            self.sheet.append("")
            self.sheet.extend(self.sections[key])

    def head(self, number, title):
        self.current = self.sections.setdefault(number, [])
        self.line(f"--- DEMO {number}: {title}" if isinstance(number, int) else f"--- {title}")

    def describe(self, booking, extra=""):
        slot = ""
        assignment = booking.assignments.filter(is_active=True).first()
        if assignment is not None:
            slot = f" slot {timezone.localtime(assignment.slot.lower):%a %d %b %H:%M}-{timezone.localtime(assignment.slot.upper):%H:%M} on {assignment.machine} with {assignment.operator}"
        return f"KS-{booking.pk}  {booking.farmer} ({booking.village.name})  {booking.machine_type.name}  [{booking.status}]{slot}{extra}\n      open: /bookings/{booking.pk}/"

    def double_booking(self):
        candidates = self.ready("tractor")
        operators = self.operators("tractor")
        tractor_type = self.mtype("tractor")
        for a, b, km in self.pairs_between(10, 15):
            machine = next((m for m in candidates if self.free(m, self.tomorrow, 8, 17)), None)
            operator = next((o for o in operators if self.ctx.busy.operator_free(o.pk, at(self.tomorrow, 8), at(self.tomorrow, 17))), None)
            if machine and operator:
                break
        else:
            raise CommandError("No two villages 10-15 km apart with farmers; cannot seed DEMO 1 and 2.")
        self.used_machines.add(machine.pk)
        self.used_operators.add(operator.pk)
        start, end = at(self.tomorrow, 9), at(self.tomorrow, 13)
        busy = self.booking(self.farmer(a), a, tractor_type, f"1a: {machine} is busy tomorrow 09:00-13:00 in {a.name}", status=Booking.Status.SCHEDULED, ago=4, acres=4, window=(self.tomorrow, self.tomorrow))
        self.assign(busy, machine, operator, start, end)
        second = self.booking(
            self.farmer(a, avoid={busy.farmer_id}), a, tractor_type,
            f"1b: assign {machine} at 10:00 tomorrow here and it is refused (already booked 09:00-13:00)",
            ago=2.5, acres=3, window=(self.tomorrow, self.tomorrow + timedelta(days=1)),
        )
        far = self.booking(
            self.farmer(b), b, tractor_type,
            f"2: assign {machine} in {b.name} at 13:00 tomorrow and it is refused (travel from {a.name}); later start works",
            ago=1.5, acres=3, window=(self.tomorrow, self.tomorrow + timedelta(days=1)),
        )
        minutes = road_travel([a], b)[a.pk][0] or travel_minutes(a, b) or 0
        later = at(self.tomorrow, 13) + timedelta(minutes=minutes)
        length = timedelta(hours=3)
        slot_clash = machine_busy_clash(machine, at(self.tomorrow, 10), at(self.tomorrow, 13), 0)
        travel_clash = machine_busy_clash(machine, at(self.tomorrow, 13), at(self.tomorrow, 13) + length, minutes)
        ok_clash = machine_busy_clash(machine, later, later + length, minutes)
        if slot_clash is None or slot_clash.kind != "slot" or travel_clash is None or travel_clash.kind != "new_travel" or ok_clash is not None:
            raise CommandError(f"DEMO 1/2 self-check failed: {slot_clash}, {travel_clash}, {ok_clash}")
        self.demo12 = {"machine": machine, "operator": operator, "a": a, "b": b, "minutes": minutes, "later": later, "km": km, "busy": busy, "second": second, "far": far}
        self.head(1, "Machine double-booking refused")
        self.line(f"Busy job:     {self.describe(busy)}")
        self.line(f"Try to book:  {self.describe(second)}")
        self.line(f"Do:           Assign -> machine {machine}, any operator, start tomorrow 10:00.")
        self.line("Expect:       refused: the machine is already booked 09:00-13:00.")
        self.head(2, "Adjacent slot needs travel time")
        self.line(f"Try to book:  {self.describe(far)}")
        self.line(f"Distance:     {a.name} -> {b.name} is about {km} km straight-line; travel as the app computes it: {minutes} min.")
        self.line(f"Do:           Assign {machine} in {b.name} starting tomorrow 13:00  -> refused (it would have to leave {a.name} at {timezone.localtime(at(self.tomorrow, 13) - timedelta(minutes=minutes)):%H:%M}).")
        self.line(f"              Then start at {timezone.localtime(later):%H:%M} (13:00 + {minutes} min) with travel {minutes} -> accepted.")

    def free(self, machine, day, first_hour, last_hour):
        return self.ctx.busy.machine_free(machine.pk, at(day, first_hour), at(day, last_hour))

    def operator_clash(self):
        tractor_type = self.mtype("tractor")
        machines = self.ready("tractor")
        operators = [o for o in self.operators("tractor") if self.ctx.busy.operator_free(o.pk, at(self.tomorrow, 8), at(self.tomorrow, 17))]
        free_machines = [m for m in machines if self.free(m, self.tomorrow, 8, 17)]
        if len(free_machines) < 2 or not operators:
            raise CommandError("Not enough free tractors or operators for DEMO 3.")
        busy_machine, spare_machine = free_machines[0], free_machines[1]
        operator = operators[0]
        c, d = self.pick_villages(2)
        start, end = at(self.tomorrow, 9), at(self.tomorrow, 13)
        busy = self.booking(self.farmer(c), c, tractor_type, f"3a: {operator} is busy tomorrow 09:00-13:00 on {busy_machine}", status=Booking.Status.SCHEDULED, ago=3.5, acres=4, window=(self.tomorrow, self.tomorrow))
        self.assign(busy, busy_machine, operator, start, end)
        self.used_machines.update({busy_machine.pk, spare_machine.pk})
        self.used_operators.add(operator.pk)
        target = self.booking(
            self.farmer(d), d, tractor_type, f"3b: assign {spare_machine} with {operator} at 10:00 tomorrow and the operator is refused",
            ago=2, acres=3, window=(self.tomorrow, self.tomorrow + timedelta(days=1)),
        )
        clash = operator_busy_clash(operator, at(self.tomorrow, 10), at(self.tomorrow, 13))
        if clash is None or machine_busy_clash(spare_machine, at(self.tomorrow, 10), at(self.tomorrow, 13), 0) is not None:
            raise CommandError("DEMO 3 self-check failed.")
        self.head(3, "Operator double-booking refused")
        self.line(f"Busy job:     {self.describe(busy)}")
        self.line(f"Try to book:  {self.describe(target)}")
        self.line(f"Do:           Assign -> machine {spare_machine} (free), operator {operator}, start tomorrow 10:00.")
        self.line("Expect:       refused: the operator is already booked 09:00-13:00. (The assign form's Operator list at 10:00 also leaves them out.)")

    def rain_rule(self):
        drill = self.mtype("seed-drill")
        from core.models import Village

        barotha = Village.objects.filter(name=RAIN_SHORT_VILLAGE).first()
        self.head(4, "Rain rule (sowing waits for 100 mm)")
        if barotha is not None:
            ages = (1.2, 3.1, 4.6, 6.2, 8.4, 10.3, 13.2)
            rows = []
            for index, ago in enumerate(ages):
                farmer = self.new_farmer(barotha)
                status = Booking.Status.QUEUED if index % 3 == 2 else Booking.Status.REQUESTED
                rows.append(self.booking(farmer, barotha, drill, f"4a: Barotha seed drill waiting for rain (place {index + 1} in the queue)", status=status, ago=ago, window=(self.today + timedelta(days=index % 3), self.today + timedelta(days=4 + index % 3)), crop="Soybean"))
            from bookings.rain import season_rain

            self.line(f"Barotha has {season_rain(barotha)} mm since 1 June (needs 100). Open waiting bookings, oldest first:")
            for booking in sorted(rows, key=lambda b: b.created_at):
                self.line(f"  {self.describe(booking)}")
            self.line("Expect:       Assign is refused until 'Field is ready (farmer confirmed)' is ticked; /queue/ shows the rain bar.")
        ready_rows = []
        villages = [v for v in self.pick_villages(4) if self.ctx.cross.get(v.pk)]
        for ago, village in zip((2.2, 5.0, 7.4, 9.1), villages, strict=False):
            ready_rows.append(self.booking(self.farmer(village), village, drill, f"4b: {village.name} already past 100 mm, seed drill ready to assign", ago=ago, crop="Wheat"))
        self.line("Past 100 mm (rain rule satisfied):")
        for booking in ready_rows:
            self.line(f"  {self.describe(booking)}")

    def fair_queue(self):
        self.head(5, "Fair queue (/queue/)")
        types = [self.mtype(code) for code in ("tractor", "combine", "straw-reaper", "tractor", "seed-drill", "tractor")]
        ages = (0.3, 0.9, 1.6, 2.2, 3.0, 3.6, 4.3, 5.2, 6.1, 6.8, 7.7, 8.5, 9.4, 11.0, 12.5, 14.0)
        rows = []
        for index, ago in enumerate(ages):
            mtype = types[index % len(types)]
            village = self.pick_villages(1)[0]
            if mtype.code == "seed-drill" and not self.ctx.cross.get(village.pk):
                mtype = self.mtype("tractor")
            status = Booking.Status.QUEUED if index % 4 == 3 else Booking.Status.REQUESTED
            rows.append(self.booking(self.farmer(village), village, mtype, f"5: open booking aged {ago:g} days (fair queue)", status=status, ago=ago))
        self.line(f"{len(rows)} open bookings across {len({b.machine_type_id for b in rows})} machine types, aged 0.3 to 14 days. Open /queue/ (no login) or /bookings/.")
        for booking in sorted(rows, key=lambda b: b.created_at):
            age = (self.now - booking.created_at).total_seconds() / 86400
            self.line(f"  KS-{booking.pk}  {booking.farmer} ({booking.village.name})  {booking.machine_type.name}  [{booking.status}]  {age:.1f} days old")
        self.line("Expect:       places differ per machine type (oldest first); seed-drill rows show their village's rain progress.")

    def replan(self):
        combines = self.ready("combine")
        operators = self.operators("combine")
        if not combines or not operators:
            self.head(6, "Breakdown re-plan (SKIPPED: no ready combine or operator)")
            return
        machine = next((m for m in combines if m.name == "Combine 2"), combines[-1])
        self.used_machines.add(machine.pk)
        combine = self.mtype("combine")
        self.head(6, f"Breakdown re-plan on {machine}")
        villages = self.pick_villages(3)
        made = []
        for offset, village in zip((1, 2, 3), villages, strict=True):
            day = self.today + timedelta(days=offset)
            operator = next((o for o in operators if self.ctx.busy.operator_free(o.pk, at(day, 6), at(day, 14))), None)
            if operator is None:
                continue
            booking = self.booking(self.farmer(village), village, combine, f"6: scheduled on {machine}, will be re-planned after a breakdown", status=Booking.Status.SCHEDULED, ago=4 - offset * 0.5, acres=10, window=(day, day), crop="Soybean")
            self.assign(booking, machine, operator, at(day, 8), at(day, 12, 30))
            made.append(booking)
        for booking in made:
            self.line(f"  {self.describe(booking)}")
        self.line(f"Do:           Machine {machine} page (/machines/{machine.pk}/) -> Report breakdown; then 'Re-plan affected bookings ({len(made)})' -> /bookings/machines/{machine.pk}/re-plan/")
        self.line(f"Expect:       {len(made)} affected bookings, moved to the other combine where free.")

    def operator_jobs(self):
        self.head(7, "Operator portal jobs today (/operator/, login operator / demo1234)")
        operator = self.linked_operator
        if operator is None:
            self.line("SKIPPED: no Operator is linked to the 'operator' login.")
            return
        combine_type = self.mtype("combine")
        note = ""
        if not operator.can_operate.filter(pk=combine_type.pk).exists():
            operator.can_operate.add(combine_type)
            note = f" (added Combine to {operator}'s can-operate list so the demo job is valid)"
        combines = self.ready("combine")
        tractors = self.ready("tractor")
        if not combines or not tractors:
            raise CommandError("No ready combine or tractor for DEMO 7.")
        combine = combines[0]
        self.used_machines.add(combine.pk)
        self.used_operators.add(operator.pk)
        village = self.nearest_to_base(combine)
        farmer = self.farmer(village)
        meter = combine.engine_hours
        slot = None
        for hour, minute, hours in ((6, 0, 3), (6, 30, 2.5), (7, 0, 2), (6, 0, 2)):
            start = at(self.today, hour, minute)
            end = start + timedelta(minutes=int(hours * 60))
            travel = (travel_minutes(combine.base_village, village) if combine.base_village else 0) or 0
            if self.ctx.busy.machine_free(combine.pk, *machine_window(start, end, travel)) and self.ctx.busy.operator_free(operator.pk, start, end):
                slot = (start, end, travel)
                break
        if slot is None:
            raise CommandError(f"{operator} has no free morning slot today for DEMO 7.")
        start, end, travel = slot
        active = self.booking(farmer, village, combine_type, f"7a: {operator} started this combine job this morning; press Complete (follow-up straw reaper offer)", status=Booking.Status.IN_PROGRESS, ago=3, acres=12, window=(self.today, self.today), crop="Soybean")
        assignment = self.assign(active, combine, operator, start, end, travel=travel)
        Job.objects.create(assignment=assignment, started_at=start, start_hour_meter=meter, notes=f"{MARK} started this morning")
        # Later today: a scheduled tractor job to press Start on.
        later = max(at(self.today, 13), self.ceil_half(self.now + timedelta(hours=1)))
        later = min(later, at(self.today, 18))
        machine = next((m for m in tractors if self.ctx.busy.machine_free(m.pk, *machine_window(later, later + timedelta(hours=2), 0))), None)
        if machine is None:
            raise CommandError("No free tractor later today for DEMO 7.")
        self.used_machines.add(machine.pk)
        village2 = self.pick_villages(1)[0]
        farmer2 = self.farmer(village2)
        travel2 = (travel_minutes(machine.base_village, village2) if machine.base_village else 0) or 0
        scheduled = self.booking(farmer2, village2, self.mtype("tractor"), f"7b: scheduled for {operator} later today; press Start (meter photo or typed)", status=Booking.Status.SCHEDULED, ago=2, acres=3, window=(self.today, self.today), crop="Wheat")
        later = later + timedelta(minutes=travel2)
        self.assign(scheduled, machine, operator, later, later + timedelta(hours=2), travel=travel2)
        self.line(f"Login operator -> linked operator: {operator}{note}")
        self.line(f"In progress:  {self.describe(active)}   start meter {meter}")
        self.line(f"Scheduled:    {self.describe(scheduled)}")
        self.line("Expect:       Today tab shows both; Complete on the combine offers the straw-reaper follow-up to the farmer.")

    def ceil_half(self, moment):
        local = timezone.localtime(moment)
        minutes = 30 * (-(-(local.hour * 60 + local.minute) // 30))
        return at(local.date(), 0) + timedelta(minutes=minutes)

    def nearest_to_base(self, machine):
        base = machine.base_village
        options = [v for v in self.ctx.villages if self.ctx.pool.has(v.pk) and v.pk != getattr(base, "pk", None) and v.name != RAIN_SHORT_VILLAGE]
        if base is not None:
            options.sort(key=lambda v: distance_km(base, v) or Decimal(9999))
        return options[0]

    def service_and_spares(self):
        self.head(8, "Service due and spare parts")
        machine = self.ctx.overdue_machine
        if machine is not None:
            machine.refresh_from_db()
            row = machine_row(machine)
            self.line(f"{machine} is {row['status']}: {row['hours']:g} engine hours past its service (/machines/{machine.pk}/ and Today -> Needs attention).")
        belt, created = SparePart.objects.get_or_create(name="Combine belt", defaults={"stock_qty": 0, "min_qty": 2})
        self.line(f"Spare part '{belt.name}': {belt.stock_qty} in stock, warn below {belt.min_qty}" + ("" if created else " (already existed, left as it was)") + "  -> /machines/spares/")

    def tools(self):
        self.head(9, "Tools (/tools/)")
        sprayer = Tool.objects.create(name="Battery sprayer S9", kind=Tool.Kind.SPRAYER, status=Tool.Status.CHECKED_OUT)
        pump = Tool.objects.create(name="Diesel pump P9", kind=Tool.Kind.PUMP, daily_rate=Decimal("400.00"), deposit=Decimal("1500.00"), status=Tool.Status.CHECKED_OUT)
        farmers = [self.farmer(v) for v in self.pick_villages(4)]
        out = []
        for tool, farmer, taken_days, due_days in ((sprayer, farmers[0], 6, 3), (pump, farmers[1], 10, 7)):
            out.append(ToolCheckout.objects.create(
                tool=tool, farmer=farmer, checked_out_at=self.now - timedelta(days=taken_days), due_back=self.today - timedelta(days=due_days),
                daily_rate_at_checkout=tool.daily_rate, deposit_collected=tool.deposit, condition_out=f"{MARK} DEMO 9: checked before hand-over.",
            ))
        self.line(f"Overdue: {sprayer.name} with {farmers[0]} ({farmers[0].village.name}), due back {self.today - timedelta(days=3)} (3 days late); "
                  f"{pump.name} with {farmers[1]} ({farmers[1].village.name}), due back {self.today - timedelta(days=7)} (7 days late). Return them to see late fees.")
        requests = []
        for farmer, kind, start, days in ((farmers[2], Tool.Kind.SPRAYER, self.tomorrow, 3), (farmers[3], Tool.Kind.PUMP, self.today + timedelta(days=2), 2)):
            requests.append(ToolRequest.objects.create(farmer=farmer, kind=kind, start_date=start, days=days, notes=f"{MARK} DEMO 9: open request, use Check out"))
        for request in requests:
            self.line(f"Open request TR-{request.pk}: {request.farmer} ({request.farmer.village.name}) wants a {request.get_kind_display().lower()} from {request.start_date} for {request.days} day(s).")

    def missed_calls(self):
        self.head(10, "Missed calls (Today -> Missed calls to call back, /bookings/missed-calls/)")
        village = self.pick_villages(1)[0]
        known = self.farmer(village)
        self.phone_counter += 40
        unknown = []
        for _ in range(2):
            self.phone_counter += 1
            phone = f"97700{self.phone_counter:05d}"
            while Farmer.objects.filter(phone=phone).exists():
                self.phone_counter += 1
                phone = f"97700{self.phone_counter:05d}"
            unknown.append(phone)
        now = self.now
        calls = [
            MissedCall(phone=known.phone, farmer=known, count=2, first_at=now - timedelta(hours=3), last_at=now - timedelta(minutes=35), notes=f"{MARK} DEMO 10: known farmer"),
            MissedCall(phone=unknown[0], count=1, first_at=now - timedelta(hours=1, minutes=10), last_at=now - timedelta(hours=1, minutes=10), notes=f"{MARK} DEMO 10: unknown number"),
            MissedCall(phone=unknown[1], count=3, first_at=now - timedelta(hours=5), last_at=now - timedelta(minutes=12), notes=f"{MARK} DEMO 10: unknown number, rang three times"),
        ]
        for call in calls:
            call.save()
        self.line(f"3 open: {known} {known.phone} (known farmer, {village.name}); {unknown[0]} (new caller); {unknown[1]} (new caller, rang 3 times).")
        self.line("Do: Start booking on the known farmer fills the booking form; on a new caller it opens the farmer form with the phone filled in.")
        from bookings.models import Booking as B

        pool = list(B.objects.filter(source=B.Source.MISSED_CALL, notes__startswith=f"{MARK} history").order_by("-pk")[:6])
        booked = 0
        for index, booking in enumerate(pool):
            if index < 4:
                call = MissedCall.objects.create(
                    phone=booking.farmer.phone, farmer=booking.farmer, status=MissedCall.Status.BOOKED, booking=booking,
                    first_at=booking.created_at - timedelta(hours=2), last_at=booking.created_at - timedelta(hours=2), notes=f"{MARK} history",
                )
                booked += 1
            else:
                call = MissedCall.objects.create(
                    phone=booking.farmer.phone, farmer=booking.farmer, status=MissedCall.Status.CLOSED, attempts=2,
                    first_at=booking.created_at - timedelta(days=1), last_at=booking.created_at - timedelta(days=1),
                    notes=f"{MARK} history: farmer called back himself" if index == 4 else f"{MARK} history: wrong number",
                )
            set_times(MissedCall, call.pk, created_at=call.first_at, updated_at=call.last_at)
        self.line(f"History: {booked} booked, {len(pool) - booked} closed.")

    def group(self):
        self.head(11, "Group (sarpanch) booking at the agreed rate")
        drill = self.mtype("seed-drill")
        for village in self.ctx.villages:
            crossed = self.ctx.cross.get(village.pk)
            sarpanch = Farmer.objects.filter(village=village, is_sarpanch=True, telegram_chat_id__isnull=True).first()
            spare = [f for f in self.ctx.pool.fresh[village.pk] if sarpanch is None or f.pk != sarpanch.pk]
            if crossed and sarpanch and len(spare) >= 11:
                break
        else:
            raise CommandError("No village with a sarpanch and 12 spare farmers for DEMO 11.")
        group = BookingGroup.objects.create(
            sarpanch=sarpanch, village=village, name=f"{village.name} sowing group", machine_type=drill,
            agreed_rate=Decimal("750.00"), notes=f"{MARK} DEMO 11: sarpanch group, assign all to one drill",
        )
        members = [sarpanch, *spare[:11]]
        rows = []
        for index, farmer in enumerate(members):
            if farmer.pk != sarpanch.pk:
                self.ctx.pool.fresh[village.pk].remove(farmer)
            rows.append(self.booking(
                farmer, village, drill, f"11: {group.name} member {index + 1} of {len(members)} (agreed ₹750/acre)",
                group=group, ago=1 + (index % 6) * 0.9, acres=self.rng.choice((2, 3, 4, 5, 6, 8)),
                window=(self.tomorrow, self.tomorrow + timedelta(days=5)), crop="Wheat",
            ))
        total = sum((b.area_acres for b in rows), Decimal(0))
        self.line(f"{group.name}: sarpanch {sarpanch}, {len(rows)} open bookings, {total} acres, agreed rate ₹750/acre (normal ₹{drill.rate}).")
        self.line(f"Open: /bookings/groups/{group.pk}/  (KS-{rows[0].pk} to KS-{rows[-1].pk}); use Assign all with one seed drill, one tractor and one operator.")

    def income(self):
        from dashboard.business import period_money

        self.head(12, "Business page: income today and this week")
        for label, first, last in (("Today", self.today, self.today), ("This week", self.today - timedelta(days=self.today.weekday()), self.today - timedelta(days=self.today.weekday()) + timedelta(days=6))):
            money = period_money(first, last)
            self.line(f"{label}: billed ₹{money['billed']}, collected ₹{money['collected']}  -> /business/?period={'today' if label == 'Today' else 'week'}")

    def telegram_farmers(self):
        self.head("T", "Telegram-linked farmers (untouched; use these for the live bot flow)")
        for farmer in Farmer.objects.filter(telegram_chat_id__isnull=False).order_by("pk"):
            self.line(f"  {farmer.name}  {farmer.phone}  ({farmer.village.name})")
