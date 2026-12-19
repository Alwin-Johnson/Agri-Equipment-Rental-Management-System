from datetime import date, timedelta
from decimal import Decimal
from io import StringIO

import httpx
import pytest
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone

from bookings.groups import assign_group
from bookings.models import Assignment, Booking, RainfallReading
from bookings.rain import RAIN_THRESHOLD_MM, rain_status, rain_totals, record_reading, season_rain, season_start
from bookings.scheduling import day_label
from core.models import Machine, MachineType, Operator, Village
from test_groups import add_open_member, group, machine, members, operator, outsider, sarpanch  # noqa: F401
from test_staff_pages import office  # noqa: F401


TODAY = timezone.localdate()


@pytest.fixture
def tractor(db):
    return MachineType.objects.create(
        name="Tractor", code="tractor", billing_unit=MachineType.BillingUnit.HOUR, rate=Decimal("1000.00"),
        needs_rain_to_open=False,
    )


@pytest.fixture
def machine_unit(machine_type):
    return Machine.objects.create(name="Seed drill 1", machine_type=machine_type)


@pytest.fixture
def operator_unit(machine_type):
    unit = Operator.objects.create(name="Operator 1", phone="9000000301", hourly_pay=Decimal("250.00"))
    unit.can_operate.add(machine_type)
    return unit


@pytest.fixture
def rain_booking(farmer, machine_type):
    return Booking.objects.create(
        farmer=farmer, machine_type=machine_type, village=farmer.village,
        area_value=Decimal("1.00"), area_unit=Booking.AreaUnit.ACRE,
        preferred_from=TODAY, preferred_to=TODAY + timedelta(days=2),
    )


def add_rain(village, mm, day=None):
    return record_reading(village, day or TODAY, Decimal(mm))


def post_assign(client, booking, machine, operator, **extra):
    data = {
        "machine": machine.pk, "operator": operator.pk,
        "start": "2026-07-01T06:00", "end": "2026-07-01T08:00", "travel_minutes": "0",
    } | extra
    return client.post(reverse("bookings:assign", args=[booking.pk]), data)


# Season and totals

def test_season_starts_on_the_most_recent_first_of_june():
    assert season_start(date(2026, 5, 31)) == date(2025, 6, 1)
    assert season_start(date(2026, 6, 1)) == date(2026, 6, 1)
    assert season_start(date(2026, 12, 19)) == date(2026, 6, 1)


def test_season_rain_sums_only_from_season_start_up_to_today(village, db):
    upto = date(2026, 9, 10)
    for day, mm in [(date(2026, 5, 31), "30"), (date(2026, 6, 1), "40"), (upto, "60"), (date(2026, 9, 11), "99")]:
        record_reading(village, day, Decimal(mm))
    assert season_rain(village, upto=upto) == Decimal("100")


def test_season_rain_ignores_other_villages(village, db):
    other = Village.objects.create(name="Dewas Road", district=village.district)
    record_reading(village, date(2026, 7, 1), Decimal("30"))
    record_reading(other, date(2026, 7, 1), Decimal("70"))
    assert season_rain(village, upto=date(2026, 7, 2)) == Decimal("30")


def test_season_rain_is_zero_without_readings(village, db):
    assert season_rain(village, upto=date(2026, 7, 2)) == Decimal("0")


def test_rain_status_ready_at_exactly_the_threshold(rain_booking):
    short = rain_status(rain_booking, mm=Decimal("99.9"), upto=TODAY)
    exact = rain_status(rain_booking, mm=RAIN_THRESHOLD_MM, upto=TODAY)
    assert short["ready"] is False and short["waiting"] is True
    assert short["short_by"] == Decimal("0.1")
    assert exact["ready"] is True and exact["waiting"] is False
    assert exact["short_by"] == Decimal("0")


def test_rain_status_for_a_booking_that_does_not_need_rain_is_always_ready(rain_booking, tractor):
    rain_booking.machine_type = tractor
    rain_booking.requires_rain = False
    status = rain_status(rain_booking, mm=Decimal("0"))
    assert status["required"] is False and status["ready"] is True and status["waiting"] is False


def test_rain_totals_are_right_and_use_one_query(village, django_assert_num_queries, db):
    other = Village.objects.create(name="Dewas Road", district=village.district)
    empty = Village.objects.create(name="Empty", district=village.district)
    record_reading(village, TODAY, Decimal("12.5"))
    record_reading(village, TODAY - timedelta(days=1), Decimal("7.5"))
    record_reading(other, TODAY, Decimal("3"))
    with django_assert_num_queries(1):
        totals = rain_totals([village.pk, other.pk, empty.pk])
    assert totals == {village.pk: Decimal("20.0"), other.pk: Decimal("3"), empty.pk: Decimal("0")}


def test_record_reading_creates_then_updates_one_row(village, db):
    record_reading(village, TODAY, Decimal("10"))
    record_reading(village, TODAY, Decimal("25"), source=RainfallReading.Source.API)
    reading = RainfallReading.objects.get(village=village, date=TODAY)
    assert reading.mm == Decimal("25") and reading.source == RainfallReading.Source.API


# Assign view

def test_assign_refuses_a_waiting_booking_and_changes_nothing(office, rain_booking, machine_unit, operator_unit, village):
    add_rain(village, "64")
    response = post_assign(office, rain_booking, machine_unit, operator_unit)
    rain_booking.refresh_from_db()
    assert response.status_code == 200
    assert "Simrol has had 64 mm of rain since 1 Jun" in str(response.context["form"].non_field_errors())
    assert rain_booking.status == Booking.Status.REQUESTED
    assert not Assignment.objects.exists()
    assert "Field is ready (farmer confirmed)" in response.content.decode()


def test_override_assigns_and_appends_the_note(office, rain_booking, machine_unit, operator_unit, village):
    add_rain(village, "64")
    response = post_assign(office, rain_booking, machine_unit, operator_unit, rain_override="on")
    rain_booking.refresh_from_db()
    assert response.status_code == 302
    assert rain_booking.status == Booking.Status.SCHEDULED
    assert Assignment.objects.filter(booking=rain_booking, is_active=True).exists()
    assert rain_booking.notes == f"Rain rule overridden by office on {day_label(TODAY)} at 64 mm."


def test_ready_booking_assigns_normally_without_a_note(office, rain_booking, machine_unit, operator_unit, village):
    add_rain(village, "100")
    response = post_assign(office, rain_booking, machine_unit, operator_unit)
    rain_booking.refresh_from_db()
    assert response.status_code == 302
    assert rain_booking.status == Booking.Status.SCHEDULED
    assert rain_booking.notes == ""


def test_booking_that_does_not_need_rain_is_unaffected(office, rain_booking, tractor, village):
    rain_booking.machine_type = tractor
    rain_booking.requires_rain = False
    rain_booking.save()
    tractor_unit = Machine.objects.create(name="Tractor 1", machine_type=tractor)
    unit_operator = Operator.objects.create(name="Driver", phone="9000000302", hourly_pay=Decimal("250.00"))
    unit_operator.can_operate.add(tractor)
    response = post_assign(office, rain_booking, tractor_unit, unit_operator)
    assert response.status_code == 302
    assert Assignment.objects.filter(booking=rain_booking).exists()
    assert "Field is ready" not in office.get(reverse("bookings:detail", args=[rain_booking.pk])).content.decode()


# Group assignment

def test_group_run_is_refused_when_one_member_is_waiting(group, members, machine, operator, village):
    add_rain(village, "64")
    bookings = [add_open_member(group, farmer) for farmer in members]
    with pytest.raises(ValidationError) as error:
        assign_group(group, machine=machine, operator=operator, start=timezone.now())
    message = " ".join(error.value.messages)
    for booking in bookings:
        assert booking.farmer.name in message
    assert "Nothing was scheduled." in message
    assert not Assignment.objects.exists()
    assert all(Booking.objects.get(pk=b.pk).status == Booking.Status.REQUESTED for b in bookings)


def test_group_override_schedules_every_member_and_notes_each(group, members, machine, operator, village):
    add_rain(village, "64")
    bookings = [add_open_member(group, farmer) for farmer in members]
    assignments = assign_group(
        group, machine=machine, operator=operator, start=timezone.now(), rain_override_by="office",
    )
    assert len(assignments) == len(members)
    for booking in bookings:
        booking.refresh_from_db()
        assert booking.status == Booking.Status.SCHEDULED
        assert booking.notes == f"Rain rule overridden by office on {day_label(TODAY)} at 64 mm."


def test_group_page_offers_override_only_when_needed(office, group, members, village):
    add_open_member(group, members[0])
    url = reverse("bookings:group-detail", args=[group.pk])
    assert "Field is ready (farmer confirmed)" in office.get(url).content.decode()
    add_rain(village, "100")
    assert "Field is ready (farmer confirmed)" not in office.get(url).content.decode()


def test_group_assign_view_needs_override_and_then_schedules(office, group, members, machine, operator, village):
    for farmer in members:
        add_open_member(group, farmer)
    url = reverse("bookings:group-assign", args=[group.pk])
    data = {"machine": machine.pk, "operator": operator.pk, "start": "2026-07-01T06:00", "travel_minutes": "0"}
    refused = office.post(url, data)
    assert refused.status_code == 200
    assert "Nothing was scheduled." in str(refused.context["assign_form"].non_field_errors())
    assert not Assignment.objects.exists()
    accepted = office.post(url, data | {"rain_override": "on"})
    assert accepted.status_code == 302
    assert Assignment.objects.count() == len(members)


# Lists and detail

def test_booking_list_shows_chip_and_waiting_filter(office, farmer, machine_type, village, tractor):
    Booking.objects.create(
        farmer=farmer, machine_type=machine_type, village=village, area_value=Decimal("1.00"),
        area_unit=Booking.AreaUnit.ACRE, preferred_from=TODAY, preferred_to=TODAY,
    )
    Booking.objects.create(
        farmer=farmer, machine_type=tractor, village=village, area_value=Decimal("2.00"),
        area_unit=Booking.AreaUnit.ACRE, preferred_from=TODAY, preferred_to=TODAY,
    )
    add_rain(village, "64")
    content = office.get(reverse("bookings:list")).content.decode()
    assert content.count("Waiting for rain · 64/100 mm") == 1
    filtered = office.get(reverse("bookings:list"), {"waiting_rain": "on"})
    assert filtered.status_code == 200
    assert [b.machine_type_id for b in filtered.context["page"].object_list] == [machine_type.pk]


def test_booking_detail_shows_the_rain_line_only_for_rain_bookings(office, rain_booking, tractor, village, farmer):
    add_rain(village, "64")
    content = office.get(reverse("bookings:detail", args=[rain_booking.pk])).content.decode()
    assert "Rain: 64 of 100 mm since 1 Jun, waiting" in content
    plain = Booking.objects.create(
        farmer=farmer, machine_type=tractor, village=village, area_value=Decimal("1.00"),
        area_unit=Booking.AreaUnit.ACRE, preferred_from=TODAY, preferred_to=TODAY,
    )
    assert "Rain: " not in office.get(reverse("bookings:detail", args=[plain.pk])).content.decode()


def test_group_detail_marks_waiting_members(office, group, members, village):
    add_open_member(group, members[0])
    add_rain(village, "64")
    content = office.get(reverse("bookings:group-detail", args=[group.pk])).content.decode()
    assert "Waiting for rain · 64/100 mm" in content


# Rainfall page

def test_rainfall_page_is_open_to_staff(office, village):
    assert office.get(reverse("bookings:rain")).status_code == 200


def test_rainfall_page_refuses_other_users(outsider, village):
    assert outsider.get(reverse("bookings:rain")).status_code == 403


def test_recording_a_reading_creates_then_updates_a_manual_row(office, village):
    url = reverse("bookings:rain")
    created = office.post(url, {"village": village.pk, "date": TODAY.isoformat(), "mm": "12.5"})
    assert created.status_code == 302
    reading = RainfallReading.objects.get(village=village, date=TODAY)
    assert reading.mm == Decimal("12.5") and reading.source == RainfallReading.Source.MANUAL
    office.post(url, {"village": village.pk, "date": TODAY.isoformat(), "mm": "20"})
    assert RainfallReading.objects.filter(village=village, date=TODAY).count() == 1
    assert RainfallReading.objects.get(village=village, date=TODAY).mm == Decimal("20")


def test_rainfall_rejects_a_future_date(office, village):
    tomorrow = TODAY + timedelta(days=1)
    response = office.post(reverse("bookings:rain"), {"village": village.pk, "date": tomorrow.isoformat(), "mm": "5"})
    assert response.status_code == 200
    assert "future date" in str(response.context["reading_form"].errors["date"])
    assert not RainfallReading.objects.exists()


def test_rainfall_page_lists_villages_with_status(office, village):
    add_rain(village, "100")
    response = office.get(reverse("bookings:rain"))
    content = response.content.decode()
    assert response.status_code == 200
    assert village.name in content
    assert "Ready" in content


# fetch_rainfall

class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


@pytest.fixture
def two_villages(village):
    village.lat, village.lng = Decimal("22.700000"), Decimal("75.870000")
    village.save(update_fields=["lat", "lng"])
    second = Village.objects.create(
        name="Dewas Road", district=village.district, lat=Decimal("22.960000"), lng=Decimal("76.050000"),
    )
    return village, second


def payload(*rows):
    return {"daily": {"time": [d.isoformat() for d, _ in rows], "precipitation_sum": [mm for _, mm in rows]}}


def test_fetch_saves_api_readings_and_sends_only_coordinates(monkeypatch, two_villages):
    village, second = two_villages
    yesterday, two_days = TODAY - timedelta(days=1), TODAY - timedelta(days=2)
    calls = []

    def fake_get(url, *, params, headers, timeout):
        calls.append((url, params, headers, timeout))
        return FakeResponse(payload((two_days, 1.25), (yesterday, None), (TODAY, 40.0), (TODAY + timedelta(days=1), 9.0)))

    monkeypatch.setattr(httpx, "get", fake_get)
    out = StringIO()
    call_command("fetch_rainfall", "--days", "3", stdout=out)
    assert len(calls) == 2
    url, params, headers, timeout = calls[0]
    assert url == "https://api.open-meteo.com/v1/forecast"
    assert params["past_days"] == 3 and params["forecast_days"] == 1 and params["timezone"] == "Asia/Kolkata"
    assert params["daily"] == "precipitation_sum" and params["latitude"] == "22.700000"
    assert headers == {"User-Agent": "KhetSaathi/1.0"} and timeout == 10
    saved = RainfallReading.objects.get(village=village, date=two_days)
    assert saved.mm == Decimal("1.3") and saved.source == RainfallReading.Source.API
    assert RainfallReading.objects.get(village=village, date=TODAY).mm == Decimal("40.0")
    assert not RainfallReading.objects.filter(date=yesterday).exists()
    assert not RainfallReading.objects.filter(date__gt=TODAY).exists()
    assert "Readings saved: 4." in out.getvalue()


def test_fetch_never_overwrites_a_manual_reading(monkeypatch, two_villages):
    village, _ = two_villages
    record_reading(village, TODAY, Decimal("5"))
    monkeypatch.setattr(httpx, "get", lambda *a, **k: FakeResponse(payload((TODAY, 40.0))))
    out = StringIO()
    call_command("fetch_rainfall", "--days", "1", "--village", str(village.pk), stdout=out)
    reading = RainfallReading.objects.get(village=village, date=TODAY)
    assert reading.mm == Decimal("5") and reading.source == RainfallReading.Source.MANUAL
    assert "skipped because they were manual: 1" in out.getvalue()


def test_fetch_dry_run_writes_nothing(monkeypatch, two_villages):
    monkeypatch.setattr(httpx, "get", lambda *a, **k: FakeResponse(payload((TODAY, 40.0))))
    out = StringIO()
    call_command("fetch_rainfall", "--days", "1", "--dry-run", stdout=out)
    assert not RainfallReading.objects.exists()
    assert "Dry run: nothing was written." in out.getvalue()


def test_one_failing_village_does_not_stop_the_others(monkeypatch, two_villages):
    village, second = two_villages

    def fake_get(url, *, params, headers, timeout):
        if params["latitude"] == "22.700000":
            raise httpx.ConnectError("network down")
        return FakeResponse(payload((TODAY, 12.0)))

    monkeypatch.setattr(httpx, "get", fake_get)
    err = StringIO()
    out = StringIO()
    call_command("fetch_rainfall", "--days", "1", stdout=out, stderr=err)
    assert "could not fetch rain for" in err.getvalue()
    assert RainfallReading.objects.get(village=second, date=TODAY).mm == Decimal("12.0")
    assert not RainfallReading.objects.filter(village=village).exists()
    assert "Failures: 1." in out.getvalue()
