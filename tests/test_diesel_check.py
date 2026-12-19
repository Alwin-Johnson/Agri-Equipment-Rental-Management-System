"""The diesel-loss check: fills against the engine hours the work took, on its own, on Today and on the machine page."""
from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone

from bookings.models import Assignment, Booking
from core.models import Machine, MachineType, Operator
from dashboard.analytics import over_norm
from operations.diesel_check import check_machine, fill_reason, flagged_machines, summarise
from operations.models import DieselFill, Job


D = Decimal
START = datetime(2026, 12, 13, 0, 0, tzinfo=timezone.get_default_timezone())
END = START + timedelta(days=7)


@pytest.fixture
def tractor_type(db):
    return MachineType.objects.create(
        name="Tractor + Rotavator", code="tractor", billing_unit="HOUR", rate=D("1000"),
        expected_litres_per_hour=D("5.00"),
    )


@pytest.fixture
def tractor(tractor_type):
    return Machine.objects.create(name="Tractor A", machine_type=tractor_type)


@pytest.fixture
def operator(db):
    return Operator.objects.create(name="Ramesh", phone="9000000201", hourly_pay=D("150"))


def make_job(machine, operator, village, farmer, start, hours):
    """A completed job of the given engine hours, starting at start."""
    end = start + timedelta(hours=float(hours))
    booking = Booking.objects.create(
        farmer=farmer, village=village, machine_type=machine.machine_type, preferred_from=start.date(),
        preferred_to=start.date(), area_value=D("4"), area_unit=Booking.AreaUnit.ACRE,
        source=Booking.Source.WALK_IN, status=Booking.Status.COMPLETED,
    )
    assignment = Assignment.objects.create(booking=booking, machine=machine, operator=operator, slot=(start, end))
    return Job.objects.create(
        assignment=assignment, started_at=start, ended_at=end,
        start_hour_meter=D("100"), end_hour_meter=D("100") + hours,
    )


def fill(machine, litres, when, cost=None, job=None):
    return DieselFill.objects.create(
        machine=machine, job=job, litres=D(litres), cost=D(cost or D(litres) * 90), filled_at=when,
    )


def test_normal_use_is_not_flagged(tractor):
    check = summarise(tractor, START, END, litres=D("12"), cost=D("1080"), hours=D("2"))
    assert check.allowed == D("13.00")
    assert check.excess == D("0.00")
    assert not check.flagged


def test_over_use_gives_the_excess_litres_and_cost(tractor):
    check = summarise(tractor, START, END, litres=D("60"), cost=D("5400"), hours=D("2"))
    assert (check.expected, check.allowed) == (D("10.00"), D("13.00"))
    assert check.excess == D("47.00")
    assert check.excess_cost == D("4230.00")  # 47 L at 90 a litre, the window's average price
    assert check.flagged and not check.no_work


def test_fill_with_no_work_is_flagged(tractor):
    check = summarise(tractor, START, END, litres=D("25"), cost=D("2250"), hours=D("0"))
    assert check.no_work and check.flagged
    assert check.excess == D("25.00")


def test_excess_under_ten_litres_is_not_flagged(tractor):
    # 2 h at 5 L/h with 30% headroom allows 13 L, so 22 L is 9 L over and 23 L is exactly 10 over.
    assert not summarise(tractor, START, END, litres=D("22"), cost=D("1980"), hours=D("2")).flagged
    assert summarise(tractor, START, END, litres=D("23"), cost=D("2070"), hours=D("2")).flagged


def test_machine_type_without_a_norm_is_never_flagged(tractor):
    tractor.machine_type.expected_litres_per_hour = None
    check = summarise(tractor, START, END, litres=D("500"), cost=D("45000"), hours=D("0"))
    assert not check.flagged and not check.no_work
    assert check.excess == D("0") and check.allowed is None


def test_tolerance_comes_from_settings(tractor, settings):
    # 25 L after 2 h: 12 L over at the default 1.30, but only 5 L over at 2.00.
    assert summarise(tractor, START, END, litres=D("25"), cost=D("2250"), hours=D("2")).flagged
    settings.DIESEL_TOLERANCE = D("2.00")
    assert not summarise(tractor, START, END, litres=D("25"), cost=D("2250"), hours=D("2")).flagged


def test_window_counts_only_work_that_overlaps_it(tractor, operator, village, farmer):
    make_job(tractor, operator, village, farmer, START + timedelta(days=1), D("2"))  # inside
    make_job(tractor, operator, village, farmer, START - timedelta(hours=1), D("3"))  # starts before, runs in
    make_job(tractor, operator, village, farmer, START - timedelta(days=2), D("4"))  # finished before the window
    make_job(tractor, operator, village, farmer, END, D("5"))  # starts exactly at the end: outside

    fill(tractor, "10", START)  # a fill at the start counts
    fill(tractor, "7", END)  # a fill at the end does not
    fill(tractor, "3", START - timedelta(seconds=1))  # nor one just before the start

    check = check_machine(tractor, START, END)
    assert check.hours == D("5")
    assert check.litres == D("10")


def test_flagged_machines_lists_the_worst_first_and_skips_the_rest(tractor, tractor_type, db):
    now = END
    recent = now - timedelta(days=1)
    big = tractor
    small = Machine.objects.create(name="Tractor B", machine_type=tractor_type)
    no_norm = Machine.objects.create(
        name="Old tractor", machine_type=MachineType.objects.create(
            name="Sprayer", code="sprayer", billing_unit="DAY", rate=D("300"),
        ),
    )
    retired = Machine.objects.create(name="Scrapped", machine_type=tractor_type, status=Machine.Status.RETIRED)
    fill(big, "60", recent, cost="5400")
    fill(small, "25", recent, cost="2250")
    fill(no_norm, "90", recent)
    fill(retired, "90", recent)

    flagged = flagged_machines(window_days=7, now=now)
    assert [check.machine.name for check in flagged] == ["Tractor A", "Tractor B"]
    assert all(check.flagged for check in flagged)


def test_per_fill_reason_for_a_fill_linked_to_a_job(tractor, operator, village, farmer):
    job = make_job(tractor, operator, village, farmer, START + timedelta(days=1), D("2"))
    over = fill(tractor, "60", job.started_at, job=job)
    fine = fill(tractor, "12", job.started_at, job=job)
    assert fill_reason(over) == "60 L for a job of 2.0 h; the norm allows about 13 L."
    assert fill_reason(fine) is None


def test_per_fill_is_not_judged_without_recorded_hours(tractor, operator, village, farmer):
    job = make_job(tractor, operator, village, farmer, START + timedelta(days=1), D("2"))
    job.start_hour_meter = None
    job.save()
    assert fill_reason(fill(tractor, "60", job.started_at, job=job)) is None
    assert fill_reason(fill(tractor, "60", START)) is None  # no job, so the window check speaks instead


def test_over_norm_tracks_the_norm_with_the_same_tolerance():
    assert over_norm(D("6.50"), D("5.00")) is False  # exactly 1.30 times the norm
    assert over_norm(D("6.51"), D("5.00")) is True
    assert over_norm(None, D("5.00")) is False
    assert over_norm(D("9"), None) is False


def test_seeded_scenario_is_added_once(db, monkeypatch):
    from operations.models import Job as JobModel

    monkeypatch.setenv("DEMO_PASSWORD", "not-the-default-1")
    call_command("seed_demo")
    call_command("seed_demo")
    assert JobModel.objects.filter(notes__startswith="Demo diesel check").count() == 1
    assert DieselFill.objects.filter(machine__name="Tractor 2", job__isnull=True).count() == 1


def test_today_machine_page_and_business_show_the_scenario(client, django_user_model, db, monkeypatch):
    monkeypatch.setenv("DEMO_PASSWORD", "not-the-default-1")
    call_command("seed_demo")

    # seed_demo creates the office (Admin) and owner (Owner) logins.
    for username, group in (("office", "Admin"), ("owner", "Owner")):
        client.force_login(django_user_model.objects.get(username=username))
        html = client.get("/").content.decode()
        assert "Possible diesel loss: Tractor 1 — 80 L filled, 8.0 h worked, expected ≤ 52 L; 28 L" in html, group
        assert "Diesel filled but no work recorded: Tractor 2 — 25 L" in html, group

    tractor = Machine.objects.get(name="Tractor 1")
    html = client.get(reverse("core:machine-detail", args=[tractor.pk])).content.decode()
    assert "⚠ Check" in html
    assert "60 L for a job of 2.0 h; the norm allows about 13 L." in html
    assert "Last 7 days: 80 L filled for 8.0 h of work (norm 5 L/h)." in html

    client.force_login(django_user_model.objects.get(username="owner"))
    business = client.get("/business/?period=season&tab=machines").content.decode()
    assert "norm 5" in business
