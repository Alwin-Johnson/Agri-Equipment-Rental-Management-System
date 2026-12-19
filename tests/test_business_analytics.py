"""The owner analytics on the Business page, checked against one small world with known numbers.

Today is Saturday 11 July 2026, so "this week" is 6-12 July with 6 elapsed days (the 12th is still to come)
and "last week" is 29 June - 5 July.
"""
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from django.utils import timezone

from billing.models import Bill, BillLine, Payment
from bookings.models import Assignment, Booking
from core.models import District, Farmer, Machine, MachineType, Operator, Village
from dashboard.analytics import business_analytics, change, previous_bounds
from operations.models import Breakdown, DieselFill, Job, ServiceLog


TODAY = date(2026, 7, 11)
D = Decimal


def at(day, hour=0, month=7):
    return datetime(2026, month, day, hour, tzinfo=timezone.get_default_timezone())


@pytest.fixture
def world(db):
    district = District.objects.create(name="Indore", bigha_to_acre=D("0.6198"))
    simrol = Village.objects.create(name="Simrol", district=district)
    sanwer = Village.objects.create(name="Sanwer", district=district)
    f1 = Farmer.objects.create(name="One", phone="9000000011", village=simrol)
    f2 = Farmer.objects.create(name="Two", phone="9000000012", village=sanwer)
    f3 = Farmer.objects.create(name="Three", phone="9000000013", village=sanwer)

    hour = MachineType.objects.create(name="Tractor", code="tractor", billing_unit="HOUR", rate=700)
    acre = MachineType.objects.create(name="Seed drill", code="seed-drill", billing_unit="ACRE", rate=500)
    day = MachineType.objects.create(name="Trolley", code="trolley", billing_unit="DAY", rate=1500)
    baler = MachineType.objects.create(name="Baler", code="baler", billing_unit="HOUR", rate=900)
    m1 = Machine.objects.create(name="Tractor A", machine_type=hour)
    m2 = Machine.objects.create(name="Seeder B", machine_type=acre)
    m3 = Machine.objects.create(name="Trolley C", machine_type=day)
    Machine.objects.create(name="Old tractor", machine_type=hour, status=Machine.Status.RETIRED)
    ravi = Operator.objects.create(name="Ravi", phone="9876543201", hourly_pay=200)
    sita = Operator.objects.create(name="Sita", phone="9876543202", hourly_pay=100)

    def booking(farmer, created, status=Booking.Status.REQUESTED, machine_type=acre):
        made = Booking.objects.create(
            farmer=farmer, village=farmer.village, machine_type=machine_type, status=status,
            preferred_from=TODAY, preferred_to=TODAY, area_value=1, area_unit="ACRE",
        )
        Booking.objects.filter(pk=made.pk).update(created_at=created)
        return made

    def assign(made, machine, operator, start, end, created=None):
        made_assignment = Assignment.objects.create(booking=made, machine=machine, operator=operator, slot=(start, end))
        if created:
            Assignment.objects.filter(pk=made_assignment.pk).update(created_at=created)
        return made_assignment

    def job(assignment, started, ended, start_meter, end_meter, acres=None, stoppage=0, **extra):
        return Job.objects.create(
            assignment=assignment, started_at=started, ended_at=ended, start_hour_meter=start_meter,
            end_hour_meter=end_meter, acres_covered=acres, stoppage_minutes=stoppage, **extra,
        )

    def bill(farmer, issued, status, *lines):
        made = Bill.objects.create(farmer=farmer, issued_on=issued, due_date=issued + timedelta(days=15), status=status)
        for line_job, unit, quantity, rate in lines:
            BillLine.objects.create(bill=made, job=line_job, description="Hire", quantity=quantity, unit=unit, rate=rate)
        return made

    def pay(made, amount, paid_at):
        Payment.objects.create(bill=made, amount=amount, method=Payment.Method.CASH, paid_at=paid_at)

    done = Booking.Status.COMPLETED

    # This week. Waits for the first assignment: 0, 2 and 5 days.
    b1 = booking(f1, at(6, 12), done)
    a1 = assign(b1, m1, ravi, at(7, 6), at(7, 20), at(6, 12))
    j1 = job(a1, at(7, 6), at(7, 16), 100, 110, acres=4, stoppage=60)
    b2 = booking(f2, at(6, 9), done)
    a2 = assign(b2, m1, ravi, at(8, 8), at(8, 12), at(8, 9))
    j2 = job(a2, at(8, 8), at(8, 12), 110, 114, acres=2)
    b3 = booking(f1, at(6, 8), done)
    a3 = assign(b3, m2, sita, at(9, 7), at(9, 13), at(11, 8))
    j3 = job(a3, at(9, 7), at(9, 13), 50, 56, acres=10, farmer_confirmation=Job.FarmerConfirmation.DISPUTED)
    b12 = booking(f3, at(15, month=6), done)
    a12 = assign(b12, Machine.objects.get(name="Trolley C"), ravi, at(8, 18), at(9, 8))
    j4 = job(a12, at(8, 18), at(9, 8), 10, 14)

    # Assigned bookings made before the week: A4 and A5 are inside the elapsed days, A6 is tomorrow.
    assign(booking(f3, at(20, month=6), Booking.Status.SCHEDULED), m2, sita, at(11, 8), at(11, 12))
    assign(booking(f3, at(21, month=6), Booking.Status.SCHEDULED), m2, ravi, at(11, 22), at(12, 2))
    assign(booking(f3, at(22, month=6), Booking.Status.SCHEDULED), m2, sita, at(12, 8), at(12, 12))
    # Waiting: two open this week, one from June. Two cancelled.
    booking(f1, at(10, 9))
    booking(f3, at(10, 10), Booking.Status.QUEUED)
    booking(f3, at(8, 10), Booking.Status.CANCELLED)
    booking(f2, at(7, 10), Booking.Status.CANCELLED)
    booking(f3, at(25, month=6))

    # Last week.
    p1 = booking(f3, at(1, 9), done)
    pa1 = assign(p1, m1, ravi, at(2, 8), at(2, 14), at(1, 9))
    pj1 = job(pa1, at(2, 8), at(2, 14), 90, 96, acres=3)
    booking(f3, at(3, 9), Booking.Status.CANCELLED)

    b_1 = bill(f1, date(2026, 7, 7), Bill.Status.PARTLY_PAID, (j1, "HOUR", 9, 700))
    b_2 = bill(f2, date(2026, 7, 8), Bill.Status.PAID, (j2, "HOUR", 4, 700))
    b_3 = bill(f1, date(2026, 7, 9), Bill.Status.ISSUED, (j3, "ACRE", 10, 500))
    b_5 = bill(f3, date(2026, 7, 9), Bill.Status.ISSUED, (j4, "DAY", 2, 1500))
    bill(f1, date(2026, 7, 8), Bill.Status.DRAFT, (None, "FLAT", 1, 999))
    prev_1 = bill(f3, date(2026, 7, 2), Bill.Status.PARTLY_PAID, (pj1, "HOUR", 6, 700))
    b_4 = bill(f2, date(2026, 7, 1), Bill.Status.PAID, (None, "FLAT", 1, 600))
    old = bill(f2, date(2026, 6, 10), Bill.Status.PARTLY_PAID, (None, "FLAT", 1, 2000))
    bill(f2, date(2026, 4, 20), Bill.Status.ISSUED, (None, "FLAT", 1, 800))
    bill(f1, date(2026, 3, 1), Bill.Status.ISSUED, (None, "FLAT", 1, 400))

    pay(b_1, 2000, at(8, 10))
    pay(b_2, 2800, at(9, 10))
    pay(b_4, 600, at(10, 10))
    pay(prev_1, 1000, at(4, 10))
    pay(old, 500, at(20, 10, month=6))
    pay(old, 300, at(3, 10))

    DieselFill.objects.create(machine=m1, job=j1, filled_at=at(7, 7), litres=20, cost=1900)
    DieselFill.objects.create(machine=m1, job=j2, filled_at=at(8, 9), litres=10, cost=950)
    DieselFill.objects.create(machine=m2, job=j3, filled_at=at(9, 8), litres=18, cost=1700)
    DieselFill.objects.create(machine=m1, filled_at=at(3, 8), litres=99, cost=9999)
    ServiceLog.objects.create(machine=m1, done_on=date(2026, 7, 10), cost=500, engine_hours_at_service=100)
    ServiceLog.objects.create(machine=m1, done_on=date(2026, 7, 5), cost=777, engine_hours_at_service=90)
    for when in (at(7, 9), at(9, 9), at(28, 9, month=6)):
        Breakdown.objects.create(machine=m1, reported_at=when, description="Stopped")
    return {"m1": m1, "m2": m2, "m3": m3, "hour": hour, "acre": acre, "day": day, "baler": baler}


def rows_by_name(report):
    return {row["machine"].name: row for row in report["machine_rows"]}


def test_previous_period_windows():
    assert previous_bounds(TODAY, "today", TODAY) == (date(2026, 7, 10), date(2026, 7, 10))
    assert previous_bounds(TODAY, "week", date(2026, 7, 6)) == (date(2026, 6, 29), date(2026, 7, 5))
    assert previous_bounds(TODAY, "season", date(2026, 6, 1)) == (date(2025, 11, 1), date(2026, 5, 31))
    assert previous_bounds(date(2026, 12, 20), "season", date(2026, 11, 1)) == (date(2026, 6, 1), date(2026, 10, 31))


def test_machine_table_for_the_week(world):
    report = business_analytics(TODAY, "week")
    rows = rows_by_name(report)
    assert report["elapsed_days"] == 6
    assert "Old tractor" not in rows
    assert [row["machine"].name for row in report["machine_rows"]] == ["Tractor A", "Seeder B", "Trolley C"]

    a = rows["Tractor A"]
    assert (a["available"], a["booked"], a["utilisation"], a["bar"], a["idle"]) == (84, D("18.00"), D("21.4"), 21, False)
    assert (a["income"], a["diesel"], a["service"], a["pay"], a["profit"]) == (D("9100"), D("2850"), D("500"), D("2800"), D("2950"))
    assert (a["hours"], a["acres"], a["litres"]) == (D("14"), D("6"), D("30"))
    assert (a["litres_per_hour"], a["litres_per_acre"]) == (D("2.14"), D("5.00"))
    assert (a["breakdowns"], a["hours_between_breakdowns"]) == (2, D("7.00"))

    b = rows["Seeder B"]
    # 6 h job, plus 4 h on the 11th, plus 2 h of the slot that runs past midnight. The 12th is not elapsed.
    assert (b["booked"], b["utilisation"], b["bar"], b["idle"]) == (D("12.00"), D("14.3"), 14, True)
    assert (b["income"], b["diesel"], b["service"], b["pay"], b["profit"]) == (D("5000"), D("1700"), D("0"), D("600"), D("2700"))
    assert (b["litres_per_hour"], b["litres_per_acre"]) == (D("3.00"), D("1.80"))
    assert (b["breakdowns"], b["hours_between_breakdowns"]) == (0, None)

    c = rows["Trolley C"]
    assert (c["booked"], c["utilisation"], c["idle"]) == (D("14.00"), D("16.7"), True)
    assert (c["income"], c["pay"], c["profit"]) == (D("3000"), D("800"), D("2200"))
    assert (c["litres_per_hour"], c["litres_per_acre"]) == (D("0.00"), None)
    assert report["fleet_utilisation"] == D("17.5")


def test_earnings_by_machine_type(world):
    rows = {row["type"].name: row for row in business_analytics(TODAY, "week")["type_rows"]}
    # Billable hours (9 + 4), not metered hours (10 + 4), because that is what the bills charge for.
    assert (rows["Tractor"]["income"], rows["Tractor"]["quantity"], rows["Tractor"]["per_unit"]) == (D("9100"), D("13.00"), D("700.00"))
    assert (rows["Seed drill"]["quantity"], rows["Seed drill"]["per_unit"]) == (D("10.00"), D("500.00"))
    # One job that ran 8 June evening to 9 June morning is two days.
    assert (rows["Trolley"]["quantity"], rows["Trolley"]["per_unit"]) == (D("2"), D("1500.00"))
    assert (rows["Baler"]["income"], rows["Baler"]["quantity"], rows["Baler"]["per_unit"]) == (D("0"), D("0"), None)
    assert rows["Tractor"]["type"].rate == 700


def test_dues_health(world):
    dues = business_analytics(TODAY, "week")["dues"]
    assert dues["total"] == D("17900")
    assert [(b["label"], b["amount"], b["share"]) for b in dues["buckets"]] == [
        ("0–30 days", D("15500"), D("86.6")),
        ("31–60 days", D("1200"), D("6.7")),
        ("61–90 days", D("800"), D("4.5")),
        ("Over 90 days", D("400"), D("2.2")),
    ]
    # Cleared in the week: the 8 July bill on 9 July (1 day) and the 1 July bill on 10 July (9 days).
    assert (dues["paid_count"], dues["average_days_to_pay"]) == (2, D("5.0"))
    # Owed at the start of the week 6200 + billed 17100. Collected 2000 + 2800 + 600.
    assert (dues["opening"], dues["collection_rate"]) == (D("6200"), D("23.2"))
    assert (dues["disputed"], dues["disputed_count"]) == (D("5000"), 1)


def test_settling_a_dispute_removes_it_from_disputed_amount(world):
    Bill.objects.filter(lines__amount=5000).update(dispute_resolved_at=timezone.now())
    dues = business_analytics(TODAY, "week")["dues"]
    assert (dues["disputed"], dues["disputed_count"]) == (D("0"), 0)


def test_demand_and_reach(world):
    report = business_analytics(TODAY, "week")
    demand = report["demand"]
    assert (demand["created"], demand["cancelled"], demand["cancellation_rate"]) == (7, 2, D("28.6"))
    assert (demand["waited"], demand["average_wait"], demand["median_wait"]) == (3, D("2.3"), D("2.0"))
    assert demand["queue"] == 3
    assert demand["top_villages"] == [("Sanwer", 4), ("Simrol", 3)]
    assert (demand["farmers"], demand["returning_farmers"], demand["repeat_share"]) == (3, 1, D("33.3"))
    assert report["reach"] == {"acres": D("16"), "farmers": 3, "villages": 2}


def test_changes_against_last_week(world):
    changes = business_analytics(TODAY, "week")["changes"]
    assert {key: value and value["text"] for key, value in changes.items()} == {
        "billed": "↑ 256% vs last week",         # 17100 against 4200 + 600
        "collected": "↑ 315% vs last week",      # 5400 against 1300
        "utilisation": "↑ 775% vs last week",    # 17.5 against 2.0
        "acres": "↑ 433% vs last week",          # 16 against 3
        "farmers": "↑ 200% vs last week",        # 3 against 1
        "cancellation_rate": "↓ 43% vs last week",  # 28.6 against 50.0
        "collection_rate": "↑ 34% vs last week",  # 23.2 against 17.3
        "average_wait": None,                    # last week's wait was 0 days, nothing to divide by
    }
    # Fewer cancellations is good news, so it is green. More money is green too.
    assert changes["cancellation_rate"]["css"] == "ok-text"
    assert changes["billed"]["css"] == "ok-text"


def test_changes_against_last_season(world):
    report = business_analytics(TODAY, "season")
    assert report["changes"]["billed"]["text"] == "↑ 1892% vs last season"  # 23900 against 800 + 400
    assert report["elapsed_days"] == 41


def test_change_colours_follow_meaning():
    assert change("cancellation_rate", D("30"), D("20"), "last week") == {"text": "↑ 50% vs last week", "css": "danger-text"}
    assert change("average_wait", D("1"), D("2"), "yesterday") == {"text": "↓ 50% vs yesterday", "css": "ok-text"}
    assert change("billed", D("10"), D("20"), "last week") == {"text": "↓ 50% vs last week", "css": "danger-text"}
    assert change("billed", D("20"), D("20"), "last week") == {"text": "→ 0% vs last week", "css": ""}
    assert change("billed", D("20"), D("0"), "last week") is None
    assert change("billed", D("20"), None, "last week") is None
    assert change("billed", None, D("20"), "last week") is None


def test_nothing_to_divide_by_shows_dashes(db):
    report = business_analytics(TODAY, "today")
    assert report["fleet_utilisation"] is None
    assert report["machine_rows"] == []
    assert report["dues"]["buckets"][0] == {"label": "0–30 days", "amount": D("0"), "share": None}
    assert (report["dues"]["average_days_to_pay"], report["dues"]["collection_rate"]) == (None, None)
    demand = report["demand"]
    assert (demand["cancellation_rate"], demand["average_wait"], demand["median_wait"], demand["repeat_share"]) == (None,) * 4
    assert demand["queue"] == 0 and demand["top_villages"] == []
    assert report["reach"] == {"acres": D("0"), "farmers": 0, "villages": 0}
    assert set(report["changes"].values()) == {None}


def test_every_tab_renders_for_owner_and_not_admin(client, django_user_model, world, monkeypatch):
    from django.contrib.auth.models import Group

    monkeypatch.setattr(timezone, "localdate", lambda *args, **kwargs: TODAY)

    owner = django_user_model.objects.create_user(username="owner")
    owner.groups.add(Group.objects.get(name="Owner"))
    admin = django_user_model.objects.create_user(username="office")
    admin.groups.add(Group.objects.get(name="Admin"))

    client.force_login(owner)
    for period in ("today", "week", "season"):
        for tab in ("overview", "machines", "dues", "demand", "pay", "loans"):
            response = client.get(f"/business/?period={period}&tab={tab}")
            assert response.status_code == 200, (period, tab)
    html = client.get("/business/?period=week&tab=overview").content.decode()
    assert "Fleet utilisation" in html and "17.5%" in html
    assert "↑ 256% vs last week" in html and "↓ 43% vs last week" in html
    assert 'class="help danger-text"' not in html
    machines = client.get("/business/?tab=machines").content.decode()
    assert '<td data-label="Profit" class="r">₹2,950</td>' in machines
    assert "Earnings by machine type" in machines and "₹700 per hour" in machines
    assert "—" in machines
    dues = client.get("/business/?tab=dues").content.decode()
    assert "Over 90 days" in dues and "86.6%" in dues
    assert "Sanwer" in client.get("/business/?tab=demand").content.decode()

    client.force_login(admin)
    for tab in ("overview", "machines", "dues", "demand"):
        assert client.get(f"/business/?tab={tab}").status_code == 403


def test_empty_business_page_shows_dashes(client, django_user_model, db):
    client.force_login(django_user_model.objects.create_superuser(username="owner"))
    for tab in ("overview", "machines", "dues", "demand"):
        assert client.get(f"/business/?period=today&tab={tab}").status_code == 200
    assert "—" in client.get("/business/?tab=overview").content.decode()


def test_hours_between_breakdowns_is_a_dash_when_no_hours_were_worked(db):
    machine = Machine.objects.create(
        name="Broken one", machine_type=MachineType.objects.create(name="Tractor", code="t", billing_unit="HOUR", rate=700),
    )
    Breakdown.objects.create(machine=machine, reported_at=at(7, 9), description="Stopped")
    (row,) = business_analytics(TODAY, "week")["machine_rows"]
    assert (row["breakdowns"], row["hours"], row["hours_between_breakdowns"]) == (1, D("0"), None)
