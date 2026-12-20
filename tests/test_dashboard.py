from html.parser import HTMLParser
from urllib.parse import urlsplit
from datetime import datetime, time, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from django.conf import settings
from django.db.backends.postgresql.psycopg_any import DateTimeTZRange
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape

from billing.models import Bill, BillLine
from bookings.models import Assignment, Booking
from core.models import District, Farmer, Machine, MachineType, Operator, Village
from dashboard.templatetags.ks import inr
from operations.models import Tool, ToolCheckout


@pytest.fixture
def staff_client(client, django_user_model, db):
    user = django_user_model.objects.create_superuser(
        username="office", first_name="Dharti", last_name="Office", password="test-password",
    )
    client.force_login(user)
    return client


def test_office_pages_require_login(client, django_user_model, db):
    user = django_user_model.objects.create_superuser(username="owner", password="test-password")
    response = client.get("/bookings/")
    assert response.status_code == 302
    assert response.url == f"{reverse('login')}?next=/bookings/"
    login = client.get(response.url)
    assert "Sign in to KhetSaathi" in login.content.decode()
    signed_in = client.post(response.url, {
        "username": user.username, "password": "test-password", "next": login.context["next"],
    })
    assert signed_in.status_code == 302
    assert signed_in.url == "/bookings/"


def test_empty_today(staff_client):
    response = staff_client.get("/")
    assert response.status_code == 200
    html = response.content.decode()
    assert "Set up KhetSaathi" in html
    assert "No work booked today. Start by setting up your business below." in html
    assert "Needs attention" not in html
    assert 'id="machines-title"' not in html
    assert 'id="money-title"' not in html


class AssetURLs(HTMLParser):
    def __init__(self):
        super().__init__()
        self.urls = []

    def handle_starttag(self, tag, attrs):
        self.urls.extend(value for key, value in attrs if value and (
            key in {"src", "poster", "srcset"} or (tag == "link" and key == "href")
        ))


@pytest.mark.parametrize("url", ["/", "/schedule/", "/bookings/", "/farmers/", "/money/"])
def test_staff_pages_use_local_assets(staff_client, url):
    html = staff_client.get(url).content.decode()
    parser = AssetURLs()
    parser.feed(html)
    for asset in parser.urls:
        parsed = urlsplit(asset)
        assert not parsed.netloc
        assert parsed.scheme in ("", "data")
    for host in ("cdn.", "unpkg", "jsdelivr", "googleapis", "gstatic"):
        assert host not in html
    assert 'href="/static/css/app.css"' in html
    assert 'src="/static/js/htmx.min.js" defer' in html


def test_today_marks_active_navigation(staff_client):
    response = staff_client.get("/")
    assert response.content.count(b'<a href="/" aria-current="page">') == 2


def add_assignment(today, farmer, machine, operator, start, end, status=Booking.Status.SCHEDULED):
    booking = Booking.objects.create(
        farmer=farmer, machine_type=machine.machine_type, village=farmer.village,
        area_value=Decimal("4.5"), area_unit=Booking.AreaUnit.ACRE,
        preferred_from=today, preferred_to=today, requires_rain=False, status=status,
    )
    local_tz = timezone.get_default_timezone()
    Assignment.objects.create(
        booking=booking, machine=machine, operator=operator,
        slot=DateTimeTZRange(
            datetime.combine(today, time(start), tzinfo=local_tz),
            datetime.combine(today, time(end), tzinfo=local_tz),
        ),
    )
    return booking


def add_bill(today, farmer, amount, due_in_days):
    bill = Bill.objects.create(
        farmer=farmer, issued_on=today - timedelta(days=7),
        due_date=today + timedelta(days=due_in_days), status=Bill.Status.ISSUED,
    )
    BillLine.objects.create(bill=bill, description="Machinery hire", quantity=1, unit=BillLine.Unit.FLAT, rate=amount)


def test_busy_today(staff_client, farmer, machine_type):
    today = timezone.localdate()
    broken = Machine.objects.create(name="Tractor 3", machine_type=machine_type, status=Machine.Status.BROKEN)
    working = Machine.objects.create(name="Seed drill 1", machine_type=machine_type)
    operator = Operator.objects.create(name="Ravi Solanki", phone="9000000011", hourly_pay=200)
    booking = add_assignment(today, farmer, working, operator, 7, 10)
    add_bill(today, farmer, 18400, -1)
    add_bill(today, farmer, 9000, 1)

    response = staff_client.get("/")
    assert response.status_code == 200
    html = response.content.decode()
    assert "1 job today" in html
    assert f"{broken.name} is broken." in html
    assert "₹18,400 overdue from 1 farmer." in html
    assert "07:00–10:00" in html
    assert farmer.name in html
    assert reverse("bookings:detail", args=[booking.pk]) in html
    assert escape(response.context["money"]["overdue_url"]) in html
    bills = staff_client.get(response.context["money"]["overdue_url"])
    assert bills.status_code == 200
    assert bills.context["page"].paginator.count == 1


def test_available_machine_overdue_for_service_shows_overdue_status(staff_client, farmer, machine_type):
    Machine.objects.create(
        name="Seed drill 1", machine_type=machine_type, status=Machine.Status.AVAILABLE,
        engine_hours=machine_type.service_interval_hours + 1,
    )
    Operator.objects.create(name="Ravi Solanki", phone="9000000011", hourly_pay=200)

    response = staff_client.get("/")
    assert response.status_code == 200
    assert "Overdue by 1 h" in response.content.decode()


@pytest.mark.parametrize(("value", "expected"), [
    (12500, "₹12,500"),
    (125000, "₹1,25,000"),
    (Decimal("99.5"), "₹99.50"),
])
def test_inr(value, expected):
    assert inr(value) == expected


def write_today_preview(preview, name, response):
    assert response.status_code == 200
    (preview / f"{name}.html").write_bytes(response.content)

    static = Path(settings.BASE_DIR) / "static"
    fonts_uri = (static / "fonts").as_uri()
    css = (static / "css/app.css").read_text(encoding="utf-8")
    css = css.replace("../fonts/", f"{fonts_uri}/")
    html = response.content.decode().replace(
        '<link rel="stylesheet" href="/static/css/app.css">', f"<style>\n{css}</style>",
    ).replace(
        'src="/static/js/htmx.min.js"', f'src="{(static / "js/htmx.min.js").as_uri()}"',
    )
    (preview / f"{name}.standalone.html").write_text(html, encoding="utf-8")


def test_render_today_previews(staff_client):
    preview = Path(settings.BASE_DIR) / ".preview"
    preview.mkdir(exist_ok=True)
    write_today_preview(preview, "today-empty", staff_client.get("/"))

    today = timezone.localdate()
    indore = District.objects.create(name="Indore", bigha_to_acre=Decimal("0.6198"))
    dewas = District.objects.create(name="Dewas", bigha_to_acre=Decimal("0.6198"))
    villages = [
        Village.objects.create(name=name, district=district)
        for name, district in [("Simrol", indore), ("Tillore Khurd", indore), ("Dudhiya", indore), ("Barotha", dewas)]
    ]
    farmers = [
        Farmer.objects.create(name=name, phone=f"90000001{index:02}", village=villages[index % 4])
        for index, name in enumerate([
            "Savitri Bai Patidar", "Ramesh Patel", "Mahendra Singh Chouhan", "Meera Parmar",
            "Suresh Verma", "Kamla Bai Solanki", "Dinesh Damitkar", "Rekha Bai Pawar",
        ])
    ]
    tractor, drill, combine, reaper = [
        MachineType.objects.create(name=name, code=code, billing_unit=unit, rate=rate)
        for name, code, unit, rate in [
            ("Tractor + Rotavator", "tractor", MachineType.BillingUnit.HOUR, 1000),
            ("Seed drill", "seed-drill", MachineType.BillingUnit.ACRE, 900),
            ("Combine", "combine", MachineType.BillingUnit.ACRE, 2000),
            ("Straw reaper", "straw-reaper", MachineType.BillingUnit.HOUR, 800),
        ]
    ]
    machines = [
        Machine.objects.create(name=name, machine_type=kind, status=status, engine_hours=hours)
        for name, kind, status, hours in [
            ("Tractor 1", tractor, Machine.Status.AVAILABLE, 95),
            ("Tractor 2", tractor, Machine.Status.AVAILABLE, 330),
            ("Tractor 3", tractor, Machine.Status.BROKEN, 170),
            ("Seed drill 1", drill, Machine.Status.AVAILABLE, 238),
            ("Combine 1", combine, Machine.Status.AVAILABLE, 110),
            ("Straw reaper 1", reaper, Machine.Status.IN_SERVICE, 210),
        ]
    ]
    operators = [
        Operator.objects.create(name=name, phone=f"90000002{index:02}", hourly_pay=220)
        for index, name in enumerate(["Ravi Solanki", "Gopal Chouhan", "Mohan Parmar"])
    ]
    for index, machine, operator, start, end, status in [
        (0, 0, 0, 7, 10, Booking.Status.COMPLETED),
        (1, 3, 1, 9, 11, Booking.Status.IN_PROGRESS),
        (2, 4, 2, 11, 14, Booking.Status.SCHEDULED),
        (3, 0, 0, 14, 17, Booking.Status.SCHEDULED),
    ]:
        add_assignment(today, farmers[index], machines[machine], operators[operator], start, end, status)
    for farmer, amount, due_in_days in [
        (farmers[0], 18400, -2), (farmers[5], 9000, 0), (farmers[6], 14600, 3),
    ]:
        add_bill(today, farmer, amount, due_in_days)

    sprayer = Tool.objects.create(name="Sprayer 2", kind=Tool.Kind.SPRAYER, status=Tool.Status.CHECKED_OUT)
    ToolCheckout.objects.create(
        tool=sprayer, farmer=farmers[1], checked_out_at=timezone.now() - timedelta(days=5),
        due_back=today - timedelta(days=3), deposit_collected=1000,
    )

    write_today_preview(preview, "today-busy", staff_client.get("/"))


def test_motion_is_guarded_for_reduced_motion():
    css = (Path(settings.BASE_DIR) / "static/css/app.css").read_text(encoding="utf-8")
    motion = css[css.index("/* 21. Motion"):]
    assert "@view-transition" not in css
    assert "view-transition-name" not in css
    guard = motion.index("@media (prefers-reduced-motion: no-preference)")
    for rule in (".toast--leaving", ".htmx-added"):
        assert guard < motion.index(rule)
    assert "transition: all" not in css


def test_today_uses_standard_header(staff_client):
    html = staff_client.get("/").content.decode()
    assert '<h1 class="h1">Today</h1>' in html
    assert "No work booked today. Start by setting up your business below." in html.split('<h1 class="h1">Today</h1>')[1].split("</header>")[0]
    head = html.split("<header")[1].split("</header>")[0]
    assert 'class="btn btn-primary"' in head and 'href="/bookings/new/"' in head and "New booking" in head
    assert 'class="today"' not in html


def test_today_subtitle_holds_job_sentence(staff_client, farmer, machine_type):
    today = timezone.localdate()
    machine = Machine.objects.create(name="Seed drill 1", machine_type=machine_type)
    operator = Operator.objects.create(name="Ravi Solanki", phone="9000000011", hourly_pay=200)
    add_assignment(today, farmer, machine, operator, 7, 10)
    head = staff_client.get("/").content.decode().split("<header")[1].split("</header>")[0]
    assert '<h1 class="h1">Today</h1>' in head
    sub = head.split('class="head-sub"')[1]
    assert "1 job today." in sub


def _slot(lower, upper, bounds="[)"):
    return DateTimeTZRange(lower, upper, bounds)


def test_clock_range_cases():
    from dashboard.templatetags.ks import clock_range
    tz = timezone.get_default_timezone()
    d = lambda day, h, m=0: datetime(2026, 12, day, h, m, tzinfo=tz)
    assert clock_range(_slot(d(20, 7), d(20, 10))) == "07:00–10:00"
    assert clock_range(_slot(d(20, 17, 32), d(20, 17, 32), "[]")) == "17:32"
    assert clock_range(_slot(d(20, 22), d(21, 2))) == "22:00 – 21 Dec 02:00"
    assert clock_range(_slot(d(20, 7), None)) == "From 07:00"
    assert clock_range(_slot(None, d(20, 7))) == "Until 07:00"
    assert clock_range(_slot(None, None)) == "Any time"
