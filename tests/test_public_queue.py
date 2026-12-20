from datetime import timedelta
from decimal import Decimal
from io import StringIO
from pathlib import Path

import httpx
import pytest
from django.conf import settings
from django.contrib.auth.models import Group
from django.db.backends.postgresql.psycopg_any import DateTimeTZRange
from django.urls import reverse
from django.utils import timezone

from bookings.models import Assignment, Booking, RainfallReading
from bookings.public_queue import public_name
from bookings.rain import record_reading
from core.models import Farmer, Machine, MachineType, Operator, Village
from test_rain import FakeResponse, payload
from test_staff_pages import office  # noqa: F401

TODAY = timezone.localdate()


@pytest.fixture
def geo_village(village):
    village.lat, village.lng = Decimal("22.700000"), Decimal("75.870000")
    village.save(update_fields=["lat", "lng"])
    return village


def make_booking(farmer, machine_type, village=None, **extra):
    return Booking.objects.create(
        farmer=farmer, machine_type=machine_type, village=village or farmer.village,
        area_value=Decimal("2.50"), area_unit=Booking.AreaUnit.ACRE,
        preferred_from=TODAY, preferred_to=TODAY + timedelta(days=2), notes="SECRET NOTE", **extra,
    )


def test_public_queue_needs_no_login_and_hides_personal_data(client, farmer, machine_type):
    farmer.name = "Meera Kumari Patel"
    farmer.save()
    make_booking(farmer, machine_type)
    response = client.get(reverse("public-queue"))
    html = response.content.decode()
    assert response.status_code == 200
    assert "Meera P." in html
    assert "Kumari" not in html and "Patel" not in html
    assert farmer.phone not in html
    assert "SECRET NOTE" not in html
    assert "₹" not in html
    assert "Simrol" in html
    assert "Seed drill" in html
    assert "2.50 ac" in html


def test_public_name():
    assert public_name(Farmer(name="Ravi Shankar Yadav")) == "Ravi Y."
    assert public_name(Farmer(name="Ravi")) == "Ravi"


def test_queue_positions_follow_fair_order_and_skip_assigned(client, farmer, machine_type, village):
    other = Farmer.objects.create(name="Sita Devi", phone="9000000002", village=village)
    third = Farmer.objects.create(name="Gopal Rao", phone="9000000003", village=village)
    first = make_booking(farmer, machine_type)
    make_booking(other, machine_type)
    make_booking(third, machine_type)
    html = client.get(reverse("public-queue")).content.decode()
    assert html.index("Meera P.") < html.index("Sita D.") < html.index("Gopal R.")
    # A filter never renumbers the places.
    filtered = client.get(reverse("public-queue"), {"machine_type": machine_type.pk}).content.decode()
    assert filtered.index("Meera P.") < filtered.index("Gopal R.")
    assert first.pk and "KS-" in html


def test_assigned_booking_shows_slot_and_status(client, farmer, machine_type):
    booking = make_booking(farmer, machine_type)
    machine = Machine.objects.create(name="SD1", machine_type=machine_type)
    operator = Operator.objects.create(name="Op", phone="9000000400", hourly_pay=Decimal("100"))
    start = timezone.localtime().replace(hour=10, minute=0, second=0, microsecond=0) + timedelta(days=1)
    Assignment.objects.create(booking=booking, machine=machine, operator=operator, slot=DateTimeTZRange(start, start + timedelta(hours=2)))
    booking.status = Booking.Status.SCHEDULED
    booking.save(update_fields=["status"])
    html = client.get(reverse("public-queue")).content.decode()
    assert "Confirmed assignment" in html and "Scheduled" in html
    assert "Op" not in html.split("Confirmed assignment")[0].split("<tbody>")[-1]  # no operator names


def test_completed_and_cancelled_bookings_are_not_listed(client, farmer, machine_type):
    booking = make_booking(farmer, machine_type)
    Booking.objects.filter(pk=booking.pk).update(status=Booking.Status.CANCELLED)
    html = client.get(reverse("public-queue")).content.decode()
    assert "Meera P." not in html
    assert "No bookings are waiting" in html


def test_rain_progress_and_village_filter(client, farmer, machine_type, geo_village):
    record_reading(geo_village, TODAY, Decimal("64.0"))
    make_booking(farmer, machine_type)
    elsewhere = Village.objects.create(name="Dhar Khurd", district=geo_village.district)
    stranger = Farmer.objects.create(name="Asha Singh", phone="9000000009", village=elsewhere)
    make_booking(stranger, machine_type)
    html = client.get(reverse("public-queue")).content.decode()
    assert "64 of 100 mm" in html and "Waiting for rain" in html
    only = client.get(reverse("public-queue"), {"village": elsewhere.pk}).content.decode()
    assert "Asha S." in only and "Meera P." not in only
    assert "Simrol" not in only.split('id="queue-h"')[0].split('id="rain-h"')[-1]


def test_htmx_poll_returns_only_the_results(client, farmer, machine_type):
    make_booking(farmer, machine_type)
    response = client.get(reverse("public-queue"), headers={"HX-Request": "true", "HX-Target": "queue-results"})
    html = response.content.decode()
    assert "Meera P." in html and "<html" not in html
    assert 'hx-trigger="every 60s"' in html


def test_share_block_and_map_data(client, farmer, machine_type, geo_village):
    record_reading(geo_village, TODAY, Decimal("120.0"))
    make_booking(farmer, machine_type)
    response = client.get(reverse("public-queue"))
    html = response.content.decode()
    assert "http://testserver/queue/" in html and "https://wa.me/?text=" in html
    assert "<svg" in html and "vendor/leaflet/leaflet.js" in html
    points = response.context["map_points"]["villages"]
    assert points == [{"name": "Simrol", "lat": 22.7, "lng": 75.87, "state": "open", "mm": "120", "queued": 1}]


def test_map_marks_waiting_and_neutral_villages(client, farmer, machine_type, geo_village):
    make_booking(farmer, machine_type)
    plain = MachineType.objects.create(name="Tractor", code="tractor", billing_unit="HOUR", rate=Decimal("900"))
    neighbour = Village.objects.create(name="Dhar Khurd", district=geo_village.district, lat=Decimal("22.8"), lng=Decimal("75.9"))
    other = Farmer.objects.create(name="Asha Singh", phone="9000000009", village=neighbour)
    make_booking(other, plain)
    states = {p["name"]: p["state"] for p in client.get(reverse("public-queue")).context["map_points"]["villages"]}
    assert states == {"Simrol": "waiting", "Dhar Khurd": "neutral"}


def test_staff_booking_list_links_to_the_public_queue(office):  # noqa: F811
    assert reverse("public-queue") in office.get(reverse("bookings:list")).content.decode()


def test_today_page_has_map_with_machines_working_today(office, farmer, machine_type, geo_village):  # noqa: F811
    booking = make_booking(farmer, machine_type)
    machine = Machine.objects.create(name="SD1", machine_type=machine_type)
    operator = Operator.objects.create(name="Op", phone="9000000400", hourly_pay=Decimal("100"))
    start = timezone.localtime().replace(hour=8, minute=0, second=0, microsecond=0)
    Assignment.objects.create(booking=booking, machine=machine, operator=operator, slot=DateTimeTZRange(start, start + timedelta(hours=2)))
    Booking.objects.filter(pk=booking.pk).update(status=Booking.Status.SCHEDULED)
    response = office.get(reverse("home"))
    assert response.status_code == 200
    assert 'id="ks-map"' in response.content.decode()
    assert response.context["map_points"]["machines"] == [
        {"name": "SD1", "lat": 22.7, "lng": 75.87, "village": "Simrol", "status": "Scheduled"},
    ]


# Fetch latest rain

def test_fetch_latest_rain_button_saves_readings_and_reports(office, geo_village, monkeypatch):  # noqa: F811
    RainfallReading.objects.create(village=geo_village, date=TODAY - timedelta(days=1), mm=Decimal("5.0"), source="MANUAL")
    Village.objects.create(name="No coords", district=geo_village.district)
    rows = ((TODAY - timedelta(days=1), 40.0), (TODAY, 12.5))
    monkeypatch.setattr(httpx, "get", lambda *a, **k: FakeResponse(payload(*rows)))
    response = office.post(reverse("bookings:rain-fetch"), follow=True)
    text = " ".join(str(m) for m in response.context["messages"])
    assert "Fetched 1 reading for 1 village; 1 village skipped; 1 manual reading kept" in text
    assert RainfallReading.objects.get(village=geo_village, date=TODAY - timedelta(days=1)).mm == Decimal("5.0")
    assert RainfallReading.objects.get(village=geo_village, date=TODAY).source == "API"


def test_fetch_latest_rain_reports_a_network_error(office, geo_village, monkeypatch):  # noqa: F811
    def down(*args, **kwargs):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(httpx, "get", down)
    response = office.post(reverse("bookings:rain-fetch"), follow=True)
    messages = list(response.context["messages"])
    assert messages[0].level_tag == "error" and "Could not fetch rain" in str(messages[0])
    assert not RainfallReading.objects.exists()


def test_fetch_latest_rain_is_post_only_and_staff_only(client, office, django_user_model):  # noqa: F811
    assert office.get(reverse("bookings:rain-fetch")).status_code == 405
    assert "Fetch latest rain" in office.get(reverse("bookings:rain")).content.decode()
    client.logout()
    assert client.post(reverse("bookings:rain-fetch")).status_code == 302
    user = django_user_model.objects.create_user(username="nobody")
    client.force_login(user)
    assert client.post(reverse("bookings:rain-fetch")).status_code == 403


def test_osm_tiles_send_origin_as_referer():
    # OSM blocks tile requests without a Referer; the site-wide policy is same-origin.
    script = (Path(settings.BASE_DIR) / "static/js/ks-map.js").read_text()
    assert 'referrerPolicy: "strict-origin-when-cross-origin"' in script
