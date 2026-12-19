from base64 import b64encode
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from re import findall
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from django.conf import settings
from django.contrib.auth.models import Group
from django.db.backends.postgresql.psycopg_any import DateTimeTZRange
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone

from billing.models import Bill
from bookings.estimates import estimate_price
from bookings.models import Assignment, Booking, BookingGroup
from bookings.scheduling import HOUR, bar_position, day_window, free_gaps, schedule_bar, week_days
from core.models import Machine, MachineType, Operator
from notifications.messages import bill_reminder, booking_message, normalize_phone, whatsapp_url
from notifications.models import NotificationLog
from test_staff_pages import assignment_data, booking_data, calendar, demo, office  # noqa: F401


def test_positions_gaps_travel_and_unavailable():
    left, right = day_window(datetime(2026, 12, 19).date())
    first = SimpleNamespace(slot=DateTimeTZRange(left + 3 * HOUR, left + 5 * HOUR), travel_minutes=25)
    second = SimpleNamespace(slot=DateTimeTZRange(left + 8 * HOUR, left + 9 * HOUR), travel_minutes=0)
    bar = schedule_bar(first, (left, right))
    assert bar["position"] == pytest.approx({"start": 100 * 3 / 14, "length": 100 * 2 / 14})
    assert bar["travel"] == pytest.approx({"start": 100 * 155 / 840, "length": 100 * 25 / 840})
    assert free_gaps((left, right), [second, first]) == [
        (left, left + 3 * HOUR - timedelta(minutes=25)),
        (left + 5 * HOUR, left + 8 * HOUR),
        (left + 9 * HOUR, right),
    ]
    assert free_gaps((left, right), [first], available=False) == []
    assert bar_position(right, right + HOUR, (left, right)) is None


def test_ist_day_and_week_bounds():
    instant = datetime(2026, 12, 18, 19, tzinfo=UTC)
    today = timezone.localdate(instant)
    assert today.isoformat() == "2026-12-19"
    week = week_days(today)
    assert len(week) == 7 and week[-1].isoformat() == "2026-12-25"
    left, right = day_window(today, working=False)
    assert left.astimezone(UTC) == datetime(2026, 12, 18, 18, 30, tzinfo=UTC)
    assert right.astimezone(UTC) == datetime(2026, 12, 19, 18, 30, tzinfo=UTC)
    assert day_window(today)[0].astimezone(UTC).hour == 0


@pytest.mark.parametrize("role", ["Admin", "Owner"])
def test_board_permissions_and_seeded_bar(client, django_user_model, demo, role):
    url = reverse("schedule:board")
    assert client.get(url).url == f"/login/?next={url}"
    user = django_user_model.objects.create_user(username=f"board-{role}")
    user.groups.add(Group.objects.get(name=role))
    client.force_login(user)
    assignment = Assignment.objects.get(booking__status=Booking.Status.IN_PROGRESS)
    booking = assignment.booking
    label = f"{booking.farmer}, {booking.village}, 9:00 to 11:00 AM, In progress, +15 min travel"
    for params in ({}, {"view": "day"}, {"view": "operators"}):
        response = client.get(url, params)
        assert response.status_code == 200
        assert f'aria-label="{label}"' in response.content.decode()
        if params.get("view") == "day":
            markup = response.content.decode().split('<section class="panel schedule__mobile"')[0]
            gaps = findall(r'class="schedule__gap-link"[^>]+aria-label="Assign Tractor 1 from ', markup)
            assert 1 <= len(gaps) <= 2
            assert 'grid-column: 7 / span 4;' in markup
            assert "9:00–11:00 AM" in markup
    assert b"Service overdue" in client.get(url).content
    operator = assignment.operator
    operator.is_active = False
    operator.save(update_fields=["is_active"])
    assert label.encode() not in client.get(url, {"view": "operators"}).content
    assert label.encode() in client.get(url, {"view": "operators", "inactive": "1"}).content


def test_assign_here_reaches_form(office, calendar):
    assignment, booking, machine, _ = calendar
    response = office.get(reverse("schedule:board"), {"view": "day"})
    row = next(row for _, rows in response.context["groups"] for row in rows if row["name"] == machine.name)
    links = row["cells"][0]["links"]
    assert len(links) == 1
    result = office.get(links[0]["url"])
    picked, url = result.context["choices"][0]
    assert picked == booking
    detail = office.get(url)
    form = detail.context["form"]
    assert form["machine"].value() == machine.pk
    assert form["start"].value().hour == 6
    assert form["end"].value().hour == 8
    assert b'T06:00"' in detail.content


@pytest.mark.usefixtures("rained_village")
def test_machine_and_time_clash_suggestions(office, calendar):
    assignment, booking, machine, operator = calendar
    url = reverse("bookings:assign", args=[booking.pk])
    data = assignment_data(assignment, operator) | {"travel_minutes": 0}
    response = office.post(url, data)
    markup = response.content.decode()
    assert markup.index('class="form-errors"') < markup.index("Try instead") < markup.index('class="form-grid"')
    alternatives = response.context["suggestions"]
    assert any(f"Use {machine}." in label for label, _ in alternatives)
    assert any("11:00 AM – 1:00 PM" in label for label, _ in alternatives)
    selected = office.get(alternatives[0][1]).context["form"]
    assert selected["machine"].value() == machine.pk
    assert selected["operator"].value() == operator.pk
    for status, hours in [(Machine.Status.BROKEN, 0), (Machine.Status.AVAILABLE, 250)]:
        machine.status, machine.engine_hours = status, hours
        machine.save(update_fields=["status", "engine_hours"])
        response = office.post(url, data)
        assert all(f"Use {machine}." not in label for label, _ in response.context["suggestions"])


@pytest.mark.usefixtures("rained_village")
def test_operator_clash_suggests_qualified_alternative(office, calendar):
    assignment, booking, machine, operator = calendar
    response = office.post(reverse("bookings:assign", args=[booking.pk]), assignment_data(assignment) | {"machine": machine.pk})
    assert any(f"Use {operator}." in label for label, _ in response.context["suggestions"])


def test_price_estimates(machine_type, farmer):
    acres = Decimal("7.50")
    machine_type.rate = Decimal("900")
    assert estimate_price(machine_type, acres)["total"] == Decimal("6750.00")
    machine_type.billing_unit = MachineType.BillingUnit.HOUR
    assert estimate_price(machine_type, acres)["total"] is None
    machine_type.billing_unit = MachineType.BillingUnit.DAY
    start = timezone.localdate()
    assert estimate_price(machine_type, acres, start, start + timedelta(days=2))["total"] == Decimal("2700.00")
    group = BookingGroup.objects.create(sarpanch=farmer, village=farmer.village, agreed_rate=Decimal("750"))
    estimate = estimate_price(machine_type, acres, start, start, group)
    assert estimate["group"] == group and estimate["total"] == Decimal("750.00")


def test_htmx_estimate_and_chips(office, demo):
    url = reverse("bookings:list")
    farmer = Booking.objects.filter(farmer__name="Ramesh Patel").first().farmer
    filters = {"status": "REQUESTED", "q": farmer.name, "village": farmer.village_id}
    response = office.get(url, filters, headers={"HX-Request": "true"})
    chips = {label: (count, link, active) for label, count, link, active in response.context["chips"]}
    assert chips["Requested"][0] == 1 and chips["Requested"][2]
    assert chips["All"][0] == Booking.objects.filter(farmer=farmer, village=farmer.village).count()
    assert not chips["Open"][2]
    assert parse_qs(urlsplit(chips["Open"][1]).query) == {"q": [farmer.name], "village": [str(farmer.village_id)]}
    assert b'aria-current="true">Requested' in response.content
    kind = MachineType.objects.get(code="seed-drill")
    estimate = office.get(reverse("bookings:acres-preview"), booking_data(farmer, kind, area_unit="ACRE", area_value="7.50"))
    assert "Estimated ₹6,750: 7.50 acres × ₹900 per acre." in estimate.content.decode()


def test_hindi_contact_messages(calendar):
    assignment, booking, _, _ = calendar
    confirmed = booking_message(assignment.booking, assignment)
    assert f"आपकी बुकिंग पक्की है: {booking.machine_type}" in confirmed
    assert f"09:00–11:00 बजे, गाँव {booking.village}" in confirmed
    assert f"{assignment.operator} ({assignment.operator.phone})" in confirmed
    queued = booking_message(booking, position=2)
    assert "कतार में आपका नंबर 2 है" in queued
    assert normalize_phone("+91 (90000) 00001") == "9000000001"
    assert normalize_phone("919000000001") == "9000000001"
    assert not whatsapp_url("001", confirmed)
    link = urlsplit(whatsapp_url("+91 90000 00001", confirmed))
    assert (link.netloc, link.path) == ("wa.me", "/919000000001")
    assert parse_qs(link.query)["text"] == [confirmed]


def test_reminder_and_upi(office, demo, settings, django_user_model, django_capture_on_commit_callbacks):
    bill = Bill.objects.get(farmer__name="Ramesh Patel")
    url = reverse("billing:detail", args=[bill.pk])
    reminder = reverse("billing:remind", args=[bill.pk])
    settings.UPI_VPA = ""
    assert office.get(reminder).status_code == 405
    csrf_client = Client(enforce_csrf_checks=True)
    csrf_client.force_login(django_user_model.objects.get(username="office"))
    assert csrf_client.post(reminder).status_code == 403
    assert not NotificationLog.objects.filter(template_key="bill_reminder").exists()
    listed = office.get(reverse("billing:list"))
    assert reminder.encode() in listed.content
    assert b"Add your UPI ID" not in office.get(url).content
    settings.NOTIFY_CHANNEL = "telegram"
    bill.farmer.telegram_chat_id = None
    bill.farmer.save(update_fields=["telegram_chat_id"])
    with django_capture_on_commit_callbacks(execute=True):
        assert office.post(reminder).url == url
    assert b"Send on WhatsApp instead" in office.get(url).content
    fallback = reverse("billing:remind-whatsapp", args=[bill.pk])
    redirect = office.post(fallback)
    assert redirect.status_code == 302 and redirect.url.startswith("https://wa.me/")
    log = NotificationLog.objects.get(template_key="bill_reminder")
    assert log.farmer == bill.farmer and log.status == log.Status.SENT and log.channel == log.Channel.WHATSAPP
    assert log.sent_at
    assert parse_qs(urlsplit(redirect.url).query)["text"] == [log.text]
    assert log.text == bill_reminder(bill, bill.balance, "")
    assert "UPI" not in log.text
    assert b"Last reminder: opened in WhatsApp" in office.get(url).content
    another_bill = Bill.objects.filter(status=Bill.Status.ISSUED).exclude(pk=bill.pk).first()
    another_bill.farmer = bill.farmer
    another_bill.save(update_fields=["farmer"])
    assert b"Last reminder: opened in WhatsApp" not in office.get(reverse("billing:detail", args=[another_bill.pk])).content
    owner = django_user_model.objects.get(username="owner")
    office.force_login(owner)
    assert b"Add your UPI ID" in office.get(url).content
    with override_settings(UPI_VPA="demo@example"):
        content = office.get(url).content.decode()
        assert 'role="img" aria-label="UPI QR' in content and "<svg" in content
        assert "by UPI to demo@example" in content
        assert "Add your UPI ID" not in content
        url = office.post(fallback).url
        assert "UPI से भुगतान करें: demo@example।" in parse_qs(urlsplit(url).query)["text"][0]


def standalone(response):
    assert response.status_code == 200
    static = Path(settings.BASE_DIR) / "static"
    css = (static / "css/app.css").read_text()
    for font in (static / "fonts").glob("*.woff2"):
        embedded = b64encode(font.read_bytes()).decode("ascii")
        css = css.replace(f"../fonts/{font.name}", f"data:font/woff2;base64,{embedded}")
    htmx = (static / "js/htmx.min.js").read_text()
    return response.content.decode().replace(
        '<link rel="stylesheet" href="/static/css/app.css">', f"<style>{css}</style>",
    ).replace('<script src="/static/js/htmx.min.js" defer></script>', f"<script>{htmx}</script>")


@pytest.mark.previews
def test_seeded_schedule_previews(office, demo, settings):
    board = reverse("schedule:board")
    today = timezone.localdate()
    machine = Machine.objects.get(name="Tractor 1")
    assignment = Assignment.objects.select_related("booking").get(booking__status=Booking.Status.IN_PROGRESS)
    alternate = Operator.objects.filter(can_operate=machine.machine_type).exclude(pk=assignment.operator_id).first()
    pick = office.get(reverse("schedule:assign"), {"machine": machine.pk, "start": (day_window(today)[0] + 6 * HOUR).isoformat()})
    booking, _ = pick.context["choices"][0]
    bill = Bill.objects.get(farmer__name="Ramesh Patel")
    settings.UPI_VPA = "dharti@upi"
    drill = MachineType.objects.get(code="seed-drill")
    clash = office.post(reverse("bookings:assign", args=[booking.pk]), assignment_data(assignment, alternate) | {"travel_minutes": 0})
    assert clash.context["suggestions"]
    pages = {
        "schedule-week": office.get(board),
        "schedule-day": office.get(board, {"view": "day", "date": today}),
        "schedule-operators": office.get(board, {"view": "operators"}),
        "schedule-assign-pick": pick,
        "booking-clash-suggestions": clash,
        "booking-new-estimate": office.get(reverse("bookings:new"), {
            "machine_type": drill.pk, "area_value": "7.50", "area_unit": "ACRE",
        }),
        "bookings-chips": office.get(reverse("bookings:list")),
        "farmer-detail-contact": office.get(reverse("core:farmer-detail", args=[bill.farmer_id])),
        "bill-upi": office.get(reverse("billing:detail", args=[bill.pk])),
        "today": office.get(reverse("home")),
    }
    target = Path(settings.BASE_DIR) / ".preview/board"
    target.mkdir(parents=True, exist_ok=True)
    for name, response in pages.items():
        (target / f"{name}.html").write_text(standalone(response), encoding="utf-8")
