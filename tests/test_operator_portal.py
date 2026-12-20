import json
import shutil
import subprocess
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from pathlib import Path

import pytest
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.test import Client
from django.utils import timezone

from bookings.models import Assignment, Booking
from core.models import Machine, Operator
from operations.models import Breakdown, DieselFill, Job

ROOT = Path(__file__).resolve().parent.parent
JPEG = b"\xff\xd8\xff\xe0" + b"0" * 32


@pytest.fixture
def operator_user(django_user_model, db):
    user = django_user_model.objects.create_user(username="ravi", password="test-password")
    user.groups.add(Group.objects.get(name="Operator"))
    return user


@pytest.fixture
def operator(operator_user):
    return Operator.objects.create(name="Ravi", phone="9000000010", hourly_pay=Decimal("250"), user=operator_user)


@pytest.fixture
def machine(machine_type):
    return Machine.objects.create(name="Tractor 1", machine_type=machine_type, engine_hours=Decimal("100"), last_service_engine_hours=Decimal("90"))


@pytest.fixture
def assignment(farmer, village, machine, machine_type, operator):
    booking = Booking.objects.create(
        farmer=farmer, village=village, machine_type=machine_type, preferred_from=timezone.localdate(),
        preferred_to=timezone.localdate(), area_value=Decimal("5"), area_unit=Booking.AreaUnit.ACRE,
        status=Booking.Status.SCHEDULED, requires_rain=False,
    )
    start = timezone.now() + timedelta(hours=1)
    return Assignment.objects.create(booking=booking, machine=machine, operator=operator, slot=(start, start + timedelta(hours=2)))


@pytest.fixture
def op_client(operator):
    client = Client()
    client.force_login(operator.user)
    return client


def login_post(client, username, password="test-password", target=""):
    return client.post("/login/", {"username": username, "password": password, "next": target})


# ---- role routing ----

def test_operator_login_lands_on_portal(client, operator_user):
    response = login_post(client, "ravi")
    assert response.status_code == 302 and response.url == "/operator/"


@pytest.mark.parametrize(("target", "destination"), [
    ("/operator/", "/operator/"),
    ("/operator/?x=1", "/operator/?x=1"),
    ("/bookings/", "/operator/"),
    ("/operator/api/jobs/", "/operator/"),
    ("https://example.invalid/operator/", "/operator/"),
])
def test_operator_login_next_stays_in_portal(client, operator_user, target, destination):
    assert login_post(client, "ravi", target=target).url == destination


def test_staff_login_routing_unchanged(client, django_user_model):
    user = django_user_model.objects.create_user(username="boss", password="test-password")
    user.groups.add(Group.objects.get(name="Admin"))
    assert login_post(client, "boss", target="/operator/").url == "/"


@pytest.mark.parametrize("url", ["/", "/bookings/", "/business/", "/money/", "/machines/", "/farmers/", "/settings/"])
def test_operator_gets_403_on_staff_pages(op_client, url):
    assert op_client.get(url).status_code == 403


def test_403_page_points_operators_to_the_portal(op_client):
    assert b'href="/operator/"' in op_client.get("/bookings/").content


@pytest.mark.parametrize("role", ["Owner", "Admin", "Mechanic"])
def test_other_roles_get_403_on_portal(django_user_model, role, db):
    user = django_user_model.objects.create_user(username=role.lower(), password="test-password")
    user.groups.add(Group.objects.get(name=role))
    client = Client()
    client.force_login(user)
    assert client.get("/operator/").status_code == 403


def test_anonymous_portal_redirects_to_sign_in(client, db):
    assert client.get("/operator/").url == "/login/?next=/operator/"


def test_portal_renders_for_linked_operator(op_client, operator):
    response = op_client.get("/operator/")
    body = response.content.decode()
    assert response.status_code == 200
    assert "Ravi" in body and 'rel="manifest"' in body and "js/operator.js" in body
    assert 'name="csrf-token"' in body
    assert response.cookies["csrftoken"]
    assert "no-store" in response["Cache-Control"] or "no-cache" in response["Cache-Control"]


def test_portal_offers_install_button_and_captures_prompt(op_client, operator):
    body = op_client.get("/operator/").content.decode()
    assert 'id="op-install"' in body
    assert "beforeinstallprompt" in body
    assert "ksInstallPrompt" in body


def test_manifest_only_linked_from_portal(op_client, client, db):
    assert 'rel="manifest"' not in client.get("/login/").content.decode()
    assert 'rel="manifest"' in op_client.get("/operator/").content.decode()


def test_portal_for_user_without_operator_record(operator_user, client):
    client.force_login(operator_user)
    response = client.get("/operator/")
    assert response.status_code == 200
    assert b"No operator profile linked" in response.content and b"js/operator.js" not in response.content


def test_portal_for_inactive_operator_record(operator, op_client):
    Operator.objects.filter(pk=operator.pk).update(is_active=False)
    assert b"No operator profile linked" in op_client.get("/operator/").content


# ---- service worker and manifest ----

def test_service_worker_is_javascript_with_portal_scope(client, db):
    response = client.get("/operator/sw.js")
    body = response.content.decode()
    assert response.status_code == 200
    assert response["Content-Type"].startswith("application/javascript")
    assert response["Service-Worker-Allowed"] == "/operator/"
    assert "no-cache" in response["Cache-Control"] or "no-store" in response["Cache-Control"]
    assert 'self.KS_SHELL = "/operator/"' in body
    assert "/static/js/operator.js" in body and "/static/css/operator.css" in body
    assert "/operator/manifest.webmanifest" in body
    assert "addEventListener(\"fetch\"" in body


def test_service_worker_precache_files_exist():
    from operations.portal_views import PRECACHE_STATIC
    for name in PRECACHE_STATIC:
        assert (ROOT / "static" / name).is_file(), name


def test_manifest(client, db):
    response = client.get("/operator/manifest.webmanifest")
    data = json.loads(response.content)
    assert response["Content-Type"].startswith("application/manifest+json")
    assert data["name"] == "KhetSaathi Operator"
    assert data["start_url"] == "/operator/" and data["scope"] == "/operator/" and data["display"] == "standalone"
    assert {icon["sizes"] for icon in data["icons"]} == {"192x192", "512x512"}


# ---- idempotent API ----

def start_payload(**extra):
    return {"reading": "100.50", "confirm": "true", **extra}


def test_start_replay_returns_existing_job(op_client, assignment):
    url = f"/operator/api/assignments/{assignment.pk}/start/"
    first = op_client.post(url, start_payload(latitude="22.7", longitude="75.8"))
    assert first.status_code == 201
    again = op_client.post(url, start_payload(reading="999"))
    assert again.status_code == 200
    assert again.json()["replayed"] is True
    assert again.json()["job"]["start_meter"] == "100.50"
    assert Job.objects.count() == 1


def test_start_for_another_operator_is_still_404(assignment, django_user_model, db):
    other = django_user_model.objects.create_user(username="other", password="x")
    other.groups.add(Group.objects.get(name="Operator"))
    Operator.objects.create(name="Other", phone="9000000011", hourly_pay=Decimal("1"), user=other)
    client = Client()
    client.force_login(other)
    assert client.post(f"/operator/api/assignments/{assignment.pk}/start/", start_payload()).status_code == 404


def test_complete_is_idempotent_and_does_not_notify_twice(op_client, assignment, monkeypatch, django_capture_on_commit_callbacks):
    sent = []
    monkeypatch.setattr("operations.operator_api.notify_completed_job", lambda job, bill: sent.append(job.pk))
    op_client.post(f"/operator/api/assignments/{assignment.pk}/start/", start_payload())
    job = Job.objects.get()
    url = f"/operator/api/jobs/{job.pk}/complete/"
    data = {"end_reading": "102.50", "acres": "5.00", "extra_field": "ignored", "confirm": "true"}
    with django_capture_on_commit_callbacks(execute=True):
        first = op_client.post(url, data)
    assert first.status_code == 200 and "replayed" not in first.json()
    with django_capture_on_commit_callbacks(execute=True):
        again = op_client.post(url, {**data, "acres": "9.00"})
    assert again.status_code == 200 and again.json()["replayed"] is True
    assert again.json()["bill"] == first.json()["bill"]
    job.refresh_from_db()
    assert job.acres_covered == Decimal("5.00")
    assert sent == [job.pk]


def test_complete_sets_location_when_missing(op_client, assignment):
    op_client.post(f"/operator/api/assignments/{assignment.pk}/start/", start_payload())
    job = Job.objects.get()
    response = op_client.post(f"/operator/api/jobs/{job.pk}/complete/", {
        "end_reading": "102", "acres": "5", "confirm": "true", "latitude": "22.700000", "longitude": "75.800000"})
    assert response.status_code == 200
    job.refresh_from_db()
    assert job.lat == Decimal("22.700000") and job.lng == Decimal("75.800000")


def test_complete_keeps_start_location(op_client, assignment):
    op_client.post(f"/operator/api/assignments/{assignment.pk}/start/", start_payload(latitude="22.1", longitude="75.1"))
    job = Job.objects.get()
    op_client.post(f"/operator/api/jobs/{job.pk}/complete/", {
        "end_reading": "102", "acres": "5", "confirm": "true", "latitude": "23", "longitude": "76"})
    job.refresh_from_db()
    assert job.lat == Decimal("22.100000")


def test_complete_requires_both_coordinates(op_client, assignment):
    op_client.post(f"/operator/api/assignments/{assignment.pk}/start/", start_payload())
    job = Job.objects.get()
    response = op_client.post(f"/operator/api/jobs/{job.pk}/complete/", {"end_reading": "102", "acres": "5", "confirm": "true", "latitude": "23"})
    assert response.status_code == 400


def test_complete_before_start_is_rejected(op_client, assignment):
    response = op_client.post("/operator/api/jobs/999/complete/", {"end_reading": "1", "acres": "1", "confirm": "true"})
    assert response.status_code == 404


def test_diesel_replay_with_same_timestamp_records_once(op_client, assignment, machine):
    op_client.post(f"/operator/api/assignments/{assignment.pk}/start/", start_payload())
    job = Job.objects.get()
    body = {"machine_id": machine.pk, "job_id": job.pk, "litres": "20.5", "cost": "2050.00",
            "filled_at": (timezone.now() - timedelta(minutes=5)).isoformat()}
    first = op_client.post("/operator/api/diesel/", json.dumps(body), content_type="application/json")
    again = op_client.post("/operator/api/diesel/", json.dumps(body), content_type="application/json")
    assert first.status_code == 201 and again.status_code == 200
    assert again.json()["replayed"] is True and again.json()["id"] == first.json()["id"]
    assert DieselFill.objects.count() == 1
    other = op_client.post("/operator/api/diesel/", json.dumps({**body, "litres": "21"}), content_type="application/json")
    assert other.status_code == 201 and DieselFill.objects.count() == 2


def test_diesel_without_timestamp_is_not_deduplicated(op_client, assignment, machine):
    body = {"machine_id": machine.pk, "litres": "10", "cost": "1000"}
    assert op_client.post("/operator/api/diesel/", json.dumps(body), content_type="application/json").status_code == 201
    assert op_client.post("/operator/api/diesel/", json.dumps(body), content_type="application/json").status_code == 201
    assert DieselFill.objects.count() == 2


def test_breakdown_replay_returns_open_report(op_client, machine, operator):
    body = json.dumps({"machine_id": machine.pk, "description": "Clutch cable snapped"})
    first = op_client.post("/operator/api/breakdowns/", body, content_type="application/json")
    again = op_client.post("/operator/api/breakdowns/", body, content_type="application/json")
    assert first.status_code == 201 and again.status_code == 200
    assert again.json()["replayed"] is True and again.json()["id"] == first.json()["id"]
    assert Breakdown.objects.count() == 1
    different = op_client.post("/operator/api/breakdowns/", json.dumps({"machine_id": machine.pk, "description": "Other fault"}), content_type="application/json")
    assert different.status_code == 400


def test_jobs_scopes_carry_assignment_ids_for_the_portal(op_client, assignment):
    data = op_client.get("/operator/api/jobs/?scope=today").json()["jobs"]
    assert data[0]["assignment_id"] == assignment.pk and data[0]["job_id"] is None


# ---- seed_demo ----

@pytest.mark.django_db
def test_seed_demo_creates_portal_operator(django_user_model, monkeypatch, settings):
    settings.DEBUG = True
    monkeypatch.delenv("DEMO_PASSWORD", raising=False)
    call_command("seed_demo", stdout=StringIO())
    user = django_user_model.objects.get(username="operator")
    assert list(user.groups.values_list("name", flat=True)) == ["Operator"]
    assert user.check_password("demo1234") and not user.is_staff
    operator = Operator.objects.get(user=user)
    start = timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)
    today = Assignment.objects.filter(operator=operator, is_active=True, slot__overlap=(start, start + timedelta(days=1)))
    assert today.exists()
    assert today.filter(booking__status=Booking.Status.IN_PROGRESS).exists()
    assert Booking.objects.count() == 31  # 30 demo bookings plus the diesel-check scenario
    client = Client()
    response = login_post(client, "operator", "demo1234")
    assert response.url == "/operator/"
    jobs = client.get("/operator/api/jobs/?scope=today").json()["jobs"]
    assert jobs

    # running it again keeps the same operator, login and job
    call_command("seed_demo", stdout=StringIO())
    assert Operator.objects.filter(user=user).count() == 1
    assert Booking.objects.count() == 31


# ---- JavaScript ----

JS_FILES = ["operator.js", "offline-queue.js", "field-area.js", "operator-sw.js"]


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
@pytest.mark.parametrize("name", JS_FILES)
def test_js_files_parse(name):
    result = subprocess.run(["node", "--check", str(ROOT / "static" / "js" / name)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_field_area_known_square():
    script = """
    const A = require(process.argv[1]);
    const R = 6378137, d = 0.001, lat = 22.7, rad = Math.PI / 180;
    const square = [{lat, lng: 75}, {lat, lng: 75 + d}, {lat: lat + d, lng: 75 + d}, {lat: lat + d, lng: 75}];
    const expected = Math.pow(R * d * rad, 2) * Math.cos((lat + d / 2) * rad);
    const m2 = A.ringAreaSquareMetres(square);
    if (Math.abs(m2 / expected - 1) > 0.001) throw new Error("area " + m2 + " vs " + expected);
    if (A.acresFromPoints(square) !== Math.round(expected / 4046.8564224 * 100) / 100) throw new Error("acres " + A.acresFromPoints(square));
    if (A.acresFromPoints(square.slice(0, 2)) !== null) throw new Error("needs 3 points");
    if (Math.abs(A.ringAreaSquareMetres(square.slice().reverse()) - m2) > 1e-6) throw new Error("orientation");
    if (Math.abs(A.distanceMetres(square[0], square[1]) - R * d * rad * Math.cos(lat * rad)) > 0.5) throw new Error("distance");
    """
    result = subprocess.run(["node", "-e", script, str(ROOT / "static" / "js" / "field-area.js")], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
