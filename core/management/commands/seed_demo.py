import os
import random
from datetime import datetime, time, timedelta
from decimal import Decimal

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management.base import BaseCommand, CommandError
from django.db import IntegrityError, connection, transaction
from django.utils import timezone

from billing.models import Bill, BillLine, Loan, LoanPayment, Payment, SubsidyClaim
from bookings.models import Assignment, Booking, BookingGroup, RainfallReading
from core.models import District, Farmer, Machine, MachineType, Mechanic, Operator, Village
from notifications.models import NotificationLog
from operations.models import Breakdown, DieselFill, Job, ServiceLog, SparePart, Tool, ToolCheckout


DEFAULT_DEMO_PASSWORD = "demo1234"
LEGACY_DEMO_FARMER_PHONE = "9008100000"
FARMERS = (
    "Savitri Bai Patidar", "Ramesh Patel", "Mahendra Singh Chouhan", "Meera Parmar",
    "Suresh Verma", "Kamla Bai Solanki", "Dinesh Damitkar", "Rekha Bai Pawar",
    "Jagdish Gurjar", "Nirmala Bai Patidar", "Mohan Baghel", "Rajendra Paliwal",
    "Sunita Sisodia", "Bhagwan Singh Rathore", "Kailash Malviya", "Geeta Yadav",
    "Babulal Kushwah", "Anita Bai Choudhary", "Prakash Dhakad", "Shanti Bai Barod",
    "Harish Mandloi", "Radheshyam Porwal", "Urmila Bai Bhilala", "Vijay Sengar", "Poonam Lodhi",
)

OPERATOR_NAMES = (
    "Ravi Solanki", "Gopal Chouhan", "Mohan Parmar", "Narayan Pawar", "Sanjay Meena",
    "Lalit Dangi", "Ramkishan Yadav", "Bharat Mukati", "Deepak Thakur", "Kishore Bhati",
)

# The business has ~1,200 farmers in 40 villages. The 25 named farmers above carry the
# bookings and bills; the rest are generated from these names so lists, search and the
# village dues look like the real business.
TOTAL_FARMERS = 1200
FIRST_NAMES = (
    "Arjun", "Bhuvan", "Chandan", "Devendra", "Gajendra", "Govind", "Hemant", "Ishwar",
    "Jitendra", "Kamal", "Lakhan", "Manoj", "Narendra", "Pawan", "Raju", "Santosh",
    "Shyam", "Tulsiram", "Umesh", "Vikram", "Yogesh", "Ashok", "Badri", "Dilip",
    "Asha Bai", "Bharti", "Durga Bai", "Ganga Bai", "Hemlata", "Jamna Bai", "Kusum Bai",
    "Lakshmi Bai", "Manju", "Pushpa Bai", "Radha Bai", "Sarita", "Shobha", "Sushila Bai",
    "Usha", "Vimla Bai",
)
SURNAMES = (
    "Patidar", "Patel", "Chouhan", "Parmar", "Verma", "Solanki", "Pawar", "Gurjar", "Baghel",
    "Paliwal", "Sisodia", "Rathore", "Malviya", "Yadav", "Kushwah", "Choudhary", "Dhakad",
    "Mandloi", "Porwal", "Sengar", "Lodhi", "Mukati", "Dangi", "Thakur", "Meena", "Bhati",
)
MORE_VILLAGES = {
    "Indore": (
        "Sanwer", "Depalpur", "Betma", "Hatod", "Manpur", "Rau", "Gautampura", "Chandrawatiganj",
        "Pigdambar", "Kodariya", "Badgonda", "Choral", "Asrawad Khurd", "Bicholi Hapsi", "Palda",
        "Datoda", "Ajnod", "Umaria", "Khudel", "Kanadia", "Ralamandal", "Dhannad", "Banedia",
        "Bhagora", "Jamburdi Hapsi", "Bhanwarasla", "Kelod Kartal", "Mangliya", "Budhaniya",
    ),
    "Dewas": ("Bhaurasa", "Tonk Khurd", "Sonkatch", "Pipalrawan", "Shipra"),
}
DISTRICT_CENTRES = {"Indore": (22.72, 75.86), "Dewas": (22.97, 76.05)}

VILLAGE_VOICE_ALIASES = {
    "Simrol": "सिमरोल", "Tillore Khurd": "तिल्लोर\nतिल्लोर खुर्द", "Dudhiya": "दुधिया",
    "Barotha": "बरोठा", "Kampel": "कम्पेल\nकंपेल", "Hasalpur": "हसलपुर", "Mhow": "महू",
    "Sanwer": "सांवेर", "Depalpur": "देपालपुर", "Betma": "बेटमा", "Hatod": "हातोद",
    "Manpur": "मानपुर", "Rau": "राऊ", "Sonkatch": "सोनकच्छ",
}
MACHINE_VOICE_ALIASES = {
    "tractor": "tractor\nrotavator\njutai\nट्रैक्टर\nरोटावेटर\nजुताई\nहल",
    "seed-drill": "seed\nbowai\nbuvai\nबोवाई\nबुवाई\nबोनी\nसीड",
    "combine": "combine\nharvester\nkatai\nकंबाइन\nहार्वेस्टर\nकटाई",
    "straw-reaper": "straw\nreaper\nbhusa\nस्ट्रॉ\nरीपर\nभूसा",
}

DEMO_PHONES = tuple(map(str, random.Random(42).sample(
    range(6_000_000_000, 10_000_000_000), TOTAL_FARMERS + len(OPERATOR_NAMES),
)))


class Command(BaseCommand):
    help = "Populate KhetSaathi with demo rentals. --reset clears all business app data first."

    def add_arguments(self, parser):
        parser.add_argument("--reset", action="store_true", help="Delete all business app records, then seed fresh demo data.")
        parser.add_argument("--reset-passwords", action="store_true", help="Set a new password for both demo logins.")

    @transaction.atomic
    def handle(self, *args, **options):
        password = os.environ.get("DEMO_PASSWORD") or DEFAULT_DEMO_PASSWORD
        if not settings.DEBUG and password == DEFAULT_DEMO_PASSWORD:
            raise CommandError("Set DEMO_PASSWORD to a strong value before seeding a non-debug site.")
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(hashtext('khetsaathi.seed_demo'))")
        if options["reset"]:
            for model in (
                NotificationLog, LoanPayment, Loan, SubsidyClaim, Payment, BillLine, Bill,
                DieselFill, Job, Assignment, ServiceLog, Breakdown, SparePart, ToolCheckout, Tool,
                Booking, BookingGroup, RainfallReading, Mechanic, Operator, Machine, MachineType, Farmer, Village, District,
            ):
                model.objects.all().delete()
        today = timezone.localdate()
        already_seeded = Farmer.objects.filter(phone__in=(DEMO_PHONES[0], LEGACY_DEMO_FARMER_PHONE)).exists()
        if already_seeded:
            self.stdout.write("Demo data already exists.")
        else:
            villages, farmers, group = seed_farmers()
            machines, operators = seed_fleet()
            jobs = seed_bookings(today, farmers, group, machines, operators)
            seed_bills(today, jobs)
            seed_logs(today, villages, farmers, machines, jobs)
            self.stdout.write(self.style.SUCCESS(
                f"Demo data ready: {len(villages)} villages, {Farmer.objects.count()} farmers, "
                f"{len(machines)} machines, {len(operators)} operators, 30 bookings and 12 bills."
            ))

        seed_diesel_check(today)
        seed_group_terms()
        seed_base_villages()
        seed_financing(today)
        seed_logins(self, password, options["reset_passwords"])
        seed_operator_login(self, password, options["reset_passwords"], today)
        seed_mechanic()
        self.stdout.write(f"Demo logins: owner (Owner), office (Admin), operator (Operator). Password: {password}")


DEMO_MECHANIC_PHONE = "9810000001"


def seed_mechanic():
    # One workshop mechanic with no Telegram chat yet, so Settings → Mechanics shows "not linked".
    Mechanic.objects.get_or_create(
        phone=DEMO_MECHANIC_PHONE, defaults={"name": "Workshop mechanic"},
    )


def seed_group_terms():
    """Name the demo sowing group, and give it a machine type and agreed rate. Only fills blank fields."""
    group = BookingGroup.objects.filter(notes="Simrol sowing group").first()
    drill = MachineType.objects.filter(code="seed-drill").first()
    if group is None or drill is None:
        return
    updates = {}
    if not group.name:
        updates["name"] = "Simrol sowing group"
    if group.machine_type_id is None:
        updates["machine_type"] = drill
    if group.agreed_rate is None:
        updates["agreed_rate"] = Decimal("800.00")
    if updates:
        BookingGroup.objects.filter(pk=group.pk).update(**updates)


def seed_base_villages():
    """Give every machine with no base village the seeded village nearest the middle of the demo area.

    Only blank machines are touched, so this is safe to run on an already-seeded database.
    """
    located = list(Village.objects.filter(lat__isnull=False, lng__isnull=False).order_by("pk"))
    if not located:
        return
    mid_lat = sum(village.lat for village in located) / len(located)
    mid_lng = sum(village.lng for village in located) / len(located)
    centre = min(located, key=lambda village: (village.lat - mid_lat) ** 2 + (village.lng - mid_lng) ** 2)
    Machine.objects.filter(base_village__isnull=True).update(base_village=centre)


def seed_logins(command, password, reset_passwords):
    users = get_user_model().objects
    for username, role, is_staff in (("owner", "Owner", True), ("office", "Admin", False)):
        user, created = users.get_or_create(username=username, defaults={"is_staff": is_staff})
        if user.is_superuser:
            command.stdout.write(f"Skipped {username}: it is a superuser.")
            continue
        user.groups.set([Group.objects.get(name=role)])
        if user.is_staff != is_staff:
            user.is_staff = is_staff
            user.save(update_fields=["is_staff"])
        if created or reset_passwords:
            user.set_password(password)
            user.save(update_fields=["password"])


def seed_operator_login(command, password, reset_passwords, today):
    """The `operator` login for the web portal, linked to an operator who has jobs today."""
    user_model = get_user_model()
    user, created = user_model.objects.get_or_create(username="operator", defaults={"is_staff": False})
    if user.is_superuser or user.is_staff:
        command.stdout.write("Skipped operator: it is a staff login.")
        return
    operator = Operator.objects.filter(user=user).first()
    if operator is None:
        midnight = datetime.combine(today, time.min, tzinfo=timezone.get_default_timezone())
        day = (midnight, midnight + timedelta(days=1))
        busy = Assignment.objects.filter(is_active=True, slot__overlap=day, operator__user__isnull=True).order_by("slot", "pk").values_list("operator", flat=True)
        operator = Operator.objects.filter(pk__in=list(busy)[:1]).first() or Operator.objects.filter(user__isnull=True, is_active=True).first()
        if operator is None:
            command.stdout.write("Skipped operator login: there is no operator to link it to.")
            return
        operator.user = user
        operator.save(update_fields=["user"])
    user.groups.set([Group.objects.get_or_create(name="Operator")[0]])
    if created or reset_passwords:
        user.set_password(password)
        user.save(update_fields=["password"])


def seed_financing(today):
    tractor = Machine.objects.filter(registration_no="MP 09 ZA 4210").first()
    combine = Machine.objects.filter(registration_no="MP 09 ZA 4212").first()
    if tractor:
        loan, created = Loan.objects.get_or_create(
            machine=tractor, lender="Dharti Cooperative Bank",
            defaults={
                "principal": 600000, "emi_amount": 15000, "emi_day_of_month": 12,
                "start_date": today.replace(day=1) - timedelta(days=90), "tenure_months": 48,
            },
        )
        if created:
            previous_month = today.replace(day=1) - timedelta(days=1)
            LoanPayment.objects.bulk_create([
                LoanPayment(loan=loan, amount=loan.emi_amount, paid_on=previous_month.replace(day=12)),
                LoanPayment(loan=loan, amount=loan.emi_amount, paid_on=today.replace(day=min(12, today.day))),
            ])
    if combine:
        SubsidyClaim.objects.get_or_create(
            machine=combine, scheme="SMAM 40%",
            defaults={"amount_claimed": 320000, "status": SubsidyClaim.Status.SUBMITTED,
                      "submitted_on": today - timedelta(days=21)},
        )


def seed_farmers():
    indore, _ = District.objects.get_or_create(name="Indore", defaults={"bigha_to_acre": Decimal("0.6198")})
    dewas, _ = District.objects.get_or_create(name="Dewas", defaults={"bigha_to_acre": Decimal("0.6250")})
    villages = [
        Village.objects.get_or_create(name=name, district=district, defaults={
            "lat": lat, "lng": lng, "voice_aliases": VILLAGE_VOICE_ALIASES.get(name, ""),
        })[0]
        for name, district, lat, lng in [
            ("Simrol", indore, "22.5189", "75.9237"),
            ("Tillore Khurd", indore, "22.6107", "75.9380"),
            ("Dudhiya", indore, "22.6802", "75.9485"),
            ("Barotha", dewas, "22.9272", "76.1754"),
            ("Kampel", indore, "22.6100", "76.0590"),
            ("Hasalpur", indore, "22.4992", "75.6844"),
        ]
    ]
    farmers = [
        Farmer.objects.create(
            name=name, phone=DEMO_PHONES[index], village=villages[index % 6],
            is_sarpanch=index in (0, 3), telegram_chat_id=800830000 + index if index % 3 == 0 else None,
            preferred_language=Farmer.Language.ENGLISH if index in (7, 16) else Farmer.Language.HINDI,
        )
        for index, name in enumerate(FARMERS)
    ]
    group = BookingGroup.objects.create(sarpanch=farmers[0], village=villages[0], notes="Simrol sowing group")

    # ponytail: generated positions near each district centre, not surveyed; close enough
    # for straight-line travel time. Replace with real coordinates if the map is shown up close.
    rng = random.Random(7)
    for district in (indore, dewas):
        lat, lng = DISTRICT_CENTRES[district.name]
        for name in MORE_VILLAGES[district.name]:
            villages.append(Village.objects.get_or_create(name=name, district=district, defaults={
                "lat": Decimal(str(round(lat + rng.uniform(-0.25, 0.25), 4))),
                "lng": Decimal(str(round(lng + rng.uniform(-0.25, 0.25), 4))),
                "voice_aliases": VILLAGE_VOICE_ALIASES.get(name, ""),
            })[0])

    first_phone = len(FARMERS) + len(OPERATOR_NAMES)
    generated = []
    for index in range(TOTAL_FARMERS - len(FARMERS)):
        village = villages[6 + index % (len(villages) - 6)]
        generated.append(Farmer(
            name=f"{rng.choice(FIRST_NAMES)} {rng.choice(SURNAMES)}",
            phone=DEMO_PHONES[first_phone + index],
            village=village,
            is_sarpanch=index < len(villages) - 6,  # the first farmer seeded in each new village
            preferred_language=Farmer.Language.ENGLISH if index % 15 == 0 else Farmer.Language.HINDI,
        ))
    Farmer.objects.bulk_create(generated)
    return villages, farmers, group


# Diesel norms (litres per engine hour) for the demo types. Only used when a type is created.
DIESEL_NORMS = {
    "tractor": Decimal("5.00"), "seed-drill": Decimal("4.50"), "combine": Decimal("12.00"), "straw-reaper": Decimal("5.00"),
}
DIESEL_PRICE = Decimal("90.00")  # rupees per litre in the demo
DIESEL_DEMO_NOTE = "Demo diesel check: a 60 L fill against a 2 h job."


def seed_fleet():
    kinds = [
        MachineType.objects.get_or_create(code=code, defaults={
            "name": name, "billing_unit": unit, "rate": rate, "needs_rain_to_open": rain,
            "voice_aliases": MACHINE_VOICE_ALIASES.get(code, ""), "expected_litres_per_hour": DIESEL_NORMS.get(code),
        })[0]
        for code, name, unit, rate, rain in [
            ("tractor", "Tractor + Rotavator", MachineType.BillingUnit.HOUR, 1000, False),
            ("seed-drill", "Seed drill", MachineType.BillingUnit.ACRE, 900, True),
            ("combine", "Combine", MachineType.BillingUnit.ACRE, 2000, False),
            ("straw-reaper", "Straw reaper", MachineType.BillingUnit.ACRE, 1200, False),
        ]
    ]
    # After a combine harvest the farmer is offered a straw reaper (instead of burning the stubble).
    MachineType.objects.filter(pk=kinds[2].pk).update(follow_up_type=kinds[3])
    # Seed drills are separate implements and need a tractor for the same slot.
    MachineType.objects.filter(pk=kinds[1].pk).update(requires_machine_type=kinds[0])
    kinds[1].requires_machine_type = kinds[0]
    machines = [
        Machine.objects.create(
            name=name, machine_type=kinds[kind], engine_hours=hours, last_service_engine_hours=last,
            status=status, registration_no=f"MP 09 ZA {4210 + index}",
        )
        for index, (name, kind, hours, last, status) in enumerate([
            ("Tractor 1", 0, 1285, 1150, Machine.Status.AVAILABLE),
            ("Seed drill 1", 1, 843, 610, Machine.Status.AVAILABLE),
            ("Combine 1", 2, 1210, 1070, Machine.Status.AVAILABLE),
            ("Straw reaper 1", 3, 634, 530, Machine.Status.AVAILABLE),
            ("Tractor 2", 0, 1582, 1300, Machine.Status.AVAILABLE),
            ("Tractor 3", 0, 995, 905, Machine.Status.BROKEN),
            ("Seed drill 2", 1, 492, 350, Machine.Status.IN_SERVICE),
            ("Combine 2", 2, 990, 850, Machine.Status.AVAILABLE),
            # Rest of the fleet: 8 tractors, 5 seed drills, 2 combines, 2 straw reapers in all.
            ("Tractor 4", 0, 720, 600, Machine.Status.AVAILABLE),
            ("Tractor 5", 0, 410, 300, Machine.Status.AVAILABLE),
            ("Tractor 6", 0, 1120, 1000, Machine.Status.AVAILABLE),
            ("Tractor 7", 0, 265, 150, Machine.Status.AVAILABLE),
            ("Tractor 8", 0, 880, 700, Machine.Status.AVAILABLE),
            ("Seed drill 3", 1, 350, 200, Machine.Status.AVAILABLE),
            ("Seed drill 4", 1, 615, 500, Machine.Status.AVAILABLE),
            ("Seed drill 5", 1, 180, 100, Machine.Status.AVAILABLE),
            ("Straw reaper 2", 3, 402, 300, Machine.Status.AVAILABLE),
        ])
    ]
    operators = []
    for index, name in enumerate(OPERATOR_NAMES):
        operator = Operator.objects.create(name=name, phone=DEMO_PHONES[len(FARMERS) + index], hourly_pay=240 + index * 20)
        operator.can_operate.add(kinds[index % len(kinds)], kinds[(index + 1) % len(kinds)])
        operators.append(operator)
    return machines, operators


def seed_bookings(today, farmers, group, machines, operators):
    jobs = []
    for index in range(30):
        farmer = farmers[index % 25]
        kind = index % 4
        machine = machines[kind]
        if index < 12:
            day = today - timedelta(days=7 - index // 2)
            status = Booking.Status.COMPLETED
        else:
            day = today + timedelta(days=(index - 12) % 8)
            status = (
                Booking.Status.IN_PROGRESS, Booking.Status.SCHEDULED, Booking.Status.REQUESTED,
                Booking.Status.QUEUED, Booking.Status.CANCELLED, Booking.Status.SCHEDULED,
            )[(index - 12) % 6]
            if status == Booking.Status.IN_PROGRESS and day != today:
                status = Booking.Status.SCHEDULED
        booking = Booking.objects.create(
            farmer=farmer, village=farmer.village, machine_type=machine.machine_type,
            preferred_from=day, preferred_to=day + timedelta(days=2),
            area_value=Decimal("4.50") + index % 10,
            area_unit=Booking.AreaUnit.BIGHA if index % 3 == 0 else Booking.AreaUnit.ACRE,
            group=group if farmer.village_id == group.village_id and index % 2 == 0 else None,
            source=Booking.Source.values[index % len(Booking.Source.values)], status=status,
            notes="Call before leaving for the field." if index % 5 == 0 else "",
        )
        if status in (Booking.Status.REQUESTED, Booking.Status.QUEUED, Booking.Status.CANCELLED):
            continue
        start = datetime.combine(day, time(9 if index < 20 else 14), tzinfo=timezone.get_default_timezone())
        end = start + timedelta(hours=2)
        assignment = Assignment.objects.create(
            booking=booking, machine=machine,
            companion_machine=machines[8] if kind == 1 else None,
            operator=operators[kind], slot=(start, end), travel_minutes=15 + 5 * kind,
        )
        if status == Booking.Status.COMPLETED:
            reading = Decimal(machine.engine_hours - 45 + index * 2)
            jobs.append(Job.objects.create(
                assignment=assignment, started_at=start, ended_at=end,
                start_hour_meter=reading, end_hour_meter=reading + 2, acres_covered=booking.area_acres,
                farmer_confirmation=Job.FarmerConfirmation.CONFIRMED, confirmed_at=end,
            ))
    return jobs


def seed_bills(today, jobs):
    for index, job in enumerate(jobs):
        booking = job.assignment.booking
        status = (Bill.Status.ISSUED, Bill.Status.PARTLY_PAID, Bill.Status.PAID, Bill.Status.ISSUED)[index % 4]
        bill = Bill.objects.create(
            farmer=booking.farmer, issued_on=timezone.localtime(job.ended_at).date(),
            due_date=today + timedelta(days=-1 - index % 3 if index % 2 == 0 else 3 + index % 6),
            status=status,
        )
        hourly = booking.machine_type.billing_unit == MachineType.BillingUnit.HOUR
        line = BillLine.objects.create(
            bill=bill, job=job, description=f"{booking.machine_type} hire",
            quantity=job.hours_worked if hourly else job.acres_covered,
            unit=BillLine.Unit.HOUR if hourly else BillLine.Unit.ACRE, rate=booking.machine_type.rate,
        )
        if status in (Bill.Status.PAID, Bill.Status.PARTLY_PAID):
            Payment.objects.create(
                bill=bill, amount=line.amount if status == Bill.Status.PAID else line.amount / 2,
                method=Payment.Method.UPI if index % 2 else Payment.Method.CASH,
                paid_at=job.ended_at + timedelta(hours=1), reference=f"DEMO-{index + 1:03}",
            )


RAIN_SHORT_VILLAGE = "Barotha"


def seed_diesel_check(today):
    """Two suspicious fills for the diesel-loss check. Idempotent: the job note marks the scenario as seeded.

    Tractor 1 gets a 60 L fill against a 2 h job this week (about 47 L over what the work explains), and
    Tractor 2, which has no work at all, gets a 25 L fill with nothing recorded against it.
    """
    if Job.objects.filter(notes=DIESEL_DEMO_NOTE).exists():
        return
    tractor = Machine.objects.filter(name="Tractor 1").first()
    idle = Machine.objects.filter(name="Tractor 2").first()
    farmer = Farmer.objects.order_by("pk").first()
    operator = Operator.objects.filter(is_active=True).order_by("pk").first()
    if not (tractor and idle and farmer and operator):
        return

    tz = timezone.get_default_timezone()
    booking = Booking.objects.create(
        farmer=farmer, village=farmer.village, machine_type=tractor.machine_type,
        preferred_from=today - timedelta(days=3), preferred_to=today - timedelta(days=3),
        area_value=Decimal("4.00"), area_unit=Booking.AreaUnit.ACRE, source=Booking.Source.WALK_IN,
        status=Booking.Status.COMPLETED, notes=DIESEL_DEMO_NOTE,
    )
    for days_back in range(1, 6):
        start = datetime.combine(today - timedelta(days=days_back), time(8), tzinfo=tz)
        try:
            # A day the tractor and operator are free. Clashes raise IntegrityError and roll back this attempt only.
            with transaction.atomic():
                assignment = Assignment.objects.create(
                    booking=booking, machine=tractor, operator=operator, slot=(start, start + timedelta(hours=2)),
                )
        except IntegrityError:
            continue
        reading = tractor.engine_hours
        job = Job.objects.create(
            assignment=assignment, started_at=start, ended_at=start + timedelta(hours=2),
            start_hour_meter=reading, end_hour_meter=reading + 2, acres_covered=booking.area_acres,
            farmer_confirmation=Job.FarmerConfirmation.CONFIRMED, confirmed_at=start + timedelta(hours=2),
            notes=DIESEL_DEMO_NOTE,
        )
        litres = Decimal("60")
        DieselFill.objects.create(machine=tractor, job=job, litres=litres, cost=litres * DIESEL_PRICE, filled_at=start)
        break
    else:
        booking.delete()
        return

    idle_litres = Decimal("25")
    DieselFill.objects.create(
        machine=idle, litres=idle_litres, cost=idle_litres * DIESEL_PRICE,
        filled_at=timezone.now() - timedelta(days=1),
    )


def seed_logs(today, villages, farmers, machines, jobs):
    for index, machine in enumerate(machines):
        ServiceLog.objects.create(
            machine=machine, done_on=today - timedelta(days=15 + index),
            engine_hours_at_service=machine.last_service_engine_hours,
            cost=2400 + index * 300, notes="Changed engine oil and checked the filters.",
        )
    Breakdown.objects.create(machine=machines[5], description="Hydraulic hose leaking near the rear lift.")
    for job in jobs[:8]:
        # About two hours of the type's norm, so these ordinary fills stay inside the diesel check's tolerance.
        norm = job.assignment.machine.machine_type.expected_litres_per_hour or Decimal("5")
        litres = min(Decimal("18"), norm * 2)
        DieselFill.objects.create(
            machine=job.assignment.machine, job=job, litres=litres, cost=litres * DIESEL_PRICE, filled_at=job.started_at,
        )
    sprayer = Tool.objects.create(name="Battery sprayer", kind=Tool.Kind.SPRAYER, status=Tool.Status.CHECKED_OUT)
    Tool.objects.create(name="Water pump", kind=Tool.Kind.PUMP)
    Tool.objects.create(name="Hand sprayer", kind=Tool.Kind.SPRAYER)
    ToolCheckout.objects.create(
        tool=sprayer, farmer=farmers[1], checked_out_at=timezone.now() - timedelta(days=5),
        due_back=today - timedelta(days=3), deposit_collected=1000, condition_out="Tank and hose checked.",
    )
    for index, village in enumerate(villages):
        for day in range(14):
            # Barotha stays short of 100 mm so the demo has a queued seed-drill booking waiting for rain.
            mm = Decimal("2") if village.name == RAIN_SHORT_VILLAGE else Decimal((index * 3 + day * 7) % 23)
            RainfallReading.objects.get_or_create(
                village=village, date=today - timedelta(days=day),
                defaults={"mm": mm, "source": RainfallReading.Source.SIMULATED},
            )
