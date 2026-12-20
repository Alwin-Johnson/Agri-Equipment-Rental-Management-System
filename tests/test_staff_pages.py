from datetime import datetime, time, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from django.conf import settings
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.db.backends.postgresql.psycopg_any import DateTimeTZRange
from django.urls import reverse
from django.utils import timezone

from billing.models import Bill, BillLine, Payment
from bookings.models import Assignment, Booking, BookingGroup, RainfallReading
from core.models import District, Farmer, Machine, MachineType, Operator, Village
from operations.models import Breakdown, DieselFill, Job, ServiceLog, Tool, ToolCheckout


@pytest.fixture
def office(client, django_user_model, db):
    user = django_user_model.objects.create_user(username="office")
    user.groups.add(Group.objects.get(name="Admin"))
    client.force_login(user)
    return client


@pytest.fixture
def demo(db, monkeypatch):
    monkeypatch.setenv("DEMO_PASSWORD", "test-demo-password")
    call_command("seed_demo")


def booking_data(farmer, machine_type, **overrides):
    today = timezone.localdate()
    return {
        "farmer": farmer.pk, "machine_type": machine_type.pk, "village": farmer.village_id,
        "area_value": "12", "area_unit": Booking.AreaUnit.BIGHA, "source": Booking.Source.PHONE_CALL,
        "preferred_from": today.isoformat(), "preferred_to": (today + timedelta(days=3)).isoformat(),
    } | overrides


def assignment_data(assignment, operator=None):
    return {
        "machine": assignment.machine_id, "operator": operator.pk if operator else assignment.operator_id,
        "start": timezone.localtime(assignment.slot.lower).strftime("%Y-%m-%dT%H:%M"),
        "end": timezone.localtime(assignment.slot.upper).strftime("%Y-%m-%dT%H:%M"),
        "travel_minutes": 15,
    }


@pytest.mark.parametrize("name", ["bookings:list", "core:machines", "core:farmers", "billing:list"])
def test_section_requires_login(client, django_user_model, db, name):
    url = reverse(name)
    response = client.get(url)
    assert response.url == f"{reverse('login')}?next={url}"
    user = django_user_model.objects.create_user(username="staff")
    user.groups.add(Group.objects.get(name="Admin"))
    client.force_login(user)
    assert client.get(url).status_code == 200


@pytest.mark.parametrize(("name", "filters", "count"), [
    ("bookings:list", {"status": "REQUESTED", "q": "Ramesh"}, 1),
    ("core:machines", {"status": "Broken"}, 1),
    ("core:farmers", {"q": "Ramesh"}, 1),
    ("billing:list", {"status": "PARTLY_PAID"}, 3),
])
def test_filters_narrow_results_and_htmx_keeps_query(office, demo, name, filters, count):
    url = reverse(name)
    all_results = office.get(url).context["page"].paginator.count
    response = office.get(url, filters, headers={"HX-Request": "true"})
    assert response.status_code == 200
    assert b'id="results"' in response.content and b"<html" not in response.content
    assert response.context["page"].paginator.count == count < all_results
    assert all(f"{field}={value}" in response.context["filter_query"] for field, value in filters.items())


def test_booking_create_edit_and_invalid_dates(office, farmer, machine_type):
    url = reverse("bookings:new")
    bad = office.post(url, booking_data(farmer, machine_type, preferred_to="2000-01-01"))
    assert bad.status_code == 200
    assert "end date must be on or after" in str(bad.context["form"].errors["preferred_to"])
    assert not Booking.objects.exists()
    created = office.post(url, booking_data(farmer, machine_type))
    booking = Booking.objects.get()
    assert created.url == reverse("bookings:detail", args=[booking.pk])
    assert booking.area_acres == Decimal("7.44")
    assert booking.requires_rain
    edited = office.post(reverse("bookings:edit", args=[booking.pk]), booking_data(farmer, machine_type, notes="Call first"))
    assert edited.status_code == 302
    booking.refresh_from_db()
    assert booking.notes == "Call first"


def test_acres_preview(office, farmer, machine_type):
    response = office.get(reverse("bookings:acres-preview"), booking_data(farmer, machine_type))
    assert b"= 7.44 acres" in response.content
    assert b"waits for 100 mm of rain" in response.content


@pytest.fixture
def calendar(farmer, machine_type):
    machine = Machine.objects.create(name="Tractor 2", machine_type=machine_type)
    other_machine = Machine.objects.create(name="Tractor 4", machine_type=machine_type)
    operators = [
        Operator.objects.create(name=name, phone=f"900830000{index}", hourly_pay=200)
        for index, name in enumerate(("Ravi", "Mohan"))
    ]
    for operator in operators:
        operator.can_operate.add(machine_type)
    day = timezone.localdate()
    first, second = [
        Booking.objects.create(
            farmer=farmer, village=farmer.village, machine_type=machine_type,
            area_value=4, area_unit="ACRE", preferred_from=day, preferred_to=day,
        )
        for _ in range(2)
    ]
    start = datetime.combine(day, time(9), tzinfo=timezone.get_default_timezone())
    assignment = Assignment.objects.create(
        booking=first, machine=machine, operator=operators[0], slot=DateTimeTZRange(start, start + timedelta(hours=2)),
    )
    return assignment, second, other_machine, operators[1]


@pytest.mark.parametrize("resource", ["machine", "operator"])
@pytest.mark.usefixtures("rained_village")
def test_assignment_clash_shows_plain_error_and_writes_nothing(office, calendar, resource):
    assignment, booking, other_machine, other_operator = calendar
    data = assignment_data(assignment, other_operator if resource == "machine" else None)
    if resource == "operator":
        data["machine"] = other_machine.pk
    response = office.post(reverse("bookings:assign", args=[booking.pk]), data)
    assert response.status_code == 200
    name = assignment.machine.name if resource == "machine" else assignment.operator.name
    assert f"{name} is already booked from 9:00 to 11:00 AM on" in response.content.decode()
    assert f"Pick another time or {resource}." in response.content.decode()
    assert booking.active_assignment is None
    assert Assignment.objects.count() == 1


@pytest.mark.usefixtures("rained_village")
def test_replan_keeps_assignment_and_cancel_frees_replacement(office, calendar):
    assignment, _, _, _ = calendar
    booking = assignment.booking
    response = office.post(reverse("bookings:replan", args=[booking.pk]), follow=True)
    assert response.status_code == 200
    assert b"Assign machine and operator" in response.content
    assignment.refresh_from_db()
    assert not assignment.is_active
    assert office.post(reverse("bookings:assign", args=[booking.pk]), assignment_data(assignment)).status_code == 302
    assert booking.assignments.count() == 2
    url = reverse("bookings:cancel", args=[booking.pk])
    assert office.get(url).status_code == 200
    assert booking.active_assignment is not None
    assert office.post(url).status_code == 302
    booking.refresh_from_db()
    assert booking.status == Booking.Status.CANCELLED
    assert booking.active_assignment is None
    assert booking.assignments.count() == 2


def test_machine_create_invalid_and_edit(office, machine_type):
    url = reverse("core:machine-new")
    data = {"name": "Tractor", "machine_type": machine_type.pk, "status": Machine.Status.AVAILABLE,
            "engine_hours": 123, "last_service_engine_hours": 100}
    invalid = office.post(url, data | {"engine_hours": -1})
    assert "engine_hours" in invalid.context["form"].errors
    assert not Machine.objects.exists()
    created = office.post(url, data)
    machine = Machine.objects.get()
    assert created.url == reverse("core:machine-detail", args=[machine.pk])
    assert office.post(reverse("core:machine-edit", args=[machine.pk]), data | {"name": "Tractor 1"}).status_code == 302
    machine.refresh_from_db()
    assert machine.name == "Tractor 1"


def test_service_breakdown_and_fix(office, machine_type):
    machine = Machine.objects.create(name="Tractor", machine_type=machine_type, engine_hours=340,
                                     last_service_engine_hours=30, status=Machine.Status.IN_SERVICE)
    service = reverse("operations:service", args=[machine.pk])
    assert office.get(service).context["form"]["engine_hours_at_service"].value() == 340
    assert office.post(service, {"done_on": timezone.localdate(), "engine_hours_at_service": 340,
                                 "cost": 1500, "notes": "Oil changed"}).status_code == 302
    machine.refresh_from_db()
    assert machine.last_service_engine_hours == 340
    assert machine.status == Machine.Status.AVAILABLE
    assert machine.servicelog_set.count() == 1
    breakdown = reverse("operations:breakdown", args=[machine.pk])
    assert office.post(breakdown, {"description": "Belt snapped"}).status_code == 302
    machine.refresh_from_db()
    assert machine.status == Machine.Status.BROKEN
    fixed_url = reverse("operations:mark-fixed", args=[machine.pk])
    assert office.get(fixed_url).status_code == 405
    assert office.post(fixed_url).status_code == 302
    machine.refresh_from_db()
    assert machine.status == Machine.Status.AVAILABLE
    assert machine.breakdown_set.get().resolved_at is not None


def test_farmer_create_and_invalid_phone(office, village):
    data = {"name": "Ramesh Patel", "village": village.pk, "preferred_language": Farmer.Language.HINDI}
    url = reverse("core:farmer-new")
    bad = office.post(url, data | {"phone": "0123"})
    assert "10-digit Indian mobile number" in str(bad.context["form"].errors["phone"])
    assert not Farmer.objects.exists()
    response = office.post(url, data | {"phone": "+91 98765 43210"})
    farmer = Farmer.objects.get()
    assert response.url == reverse("core:farmer-detail", args=[farmer.pk])
    assert farmer.phone == "9876543210"


def test_payment_partial_full_and_overpayment(office, farmer):
    today = timezone.localdate()
    bill = Bill.objects.create(farmer=farmer, issued_on=today, due_date=today, status=Bill.Status.ISSUED)
    BillLine.objects.create(bill=bill, description="Tractor hire", quantity=2, unit=BillLine.Unit.HOUR, rate=1000)
    url = reverse("billing:detail", args=[bill.pk])
    data = {"method": Payment.Method.CASH, "paid_at": timezone.localtime().strftime("%Y-%m-%dT%H:%M")}
    for amount in ("0", "2001"):
        bad = office.post(url, data | {"amount": amount})
        assert "amount" in bad.context["form"].errors
    assert not bill.payments.exists()
    assert office.post(url, data | {"amount": "500"}).status_code == 302
    bill.refresh_from_db()
    assert bill.status == Bill.Status.PARTLY_PAID
    farmers = office.get(reverse("core:farmers"))
    assert farmers.context["page"][0].owed == Decimal("1500")
    assert office.get(url).context["form"]["amount"].value() == Decimal("1500")
    assert office.post(url, data | {"amount": "1500"}).status_code == 302
    bill.refresh_from_db()
    assert bill.status == Bill.Status.PAID
    assert bill.balance == 0
    assert bill.payments.count() == 2


def test_seed_demo_runs_twice(demo):
    call_command("seed_demo")
    for model, count in [
        (District, 2), (Village, 40), (MachineType, 4), (Machine, 17), (Operator, 10), (Farmer, 1200),
        (BookingGroup, 1), (Booking, 31), (Job, 13), (Bill, 12), (BillLine, 12), (Payment, 6),
        (Tool, 3), (ToolCheckout, 1), (ServiceLog, 17), (Breakdown, 1), (DieselFill, 10), (RainfallReading, 560),
    ]:
        assert model.objects.count() == count, model.__name__
    assert set(Booking.objects.values_list("status", flat=True)) == set(Booking.Status.values)
    assert ToolCheckout.objects.get().is_overdue


def test_staff_login_uses_own_template_and_logout_redirects(client, office):
    assert client.post(reverse("logout")).url == reverse("login")
    response = client.get(reverse("login"))
    assert "registration/login.html" in [template.name for template in response.templates]
    assert b"Sign in to KhetSaathi" in response.content
    failed = client.post(reverse("login"), {"username": "office", "password": "wrong"})
    assert b"Check your username and password" in failed.content


@pytest.mark.previews
def test_render_staff_previews(office, demo):
    from django.test import Client

    assigned = Assignment.objects.select_related("booking", "machine", "operator").get(
        booking__status=Booking.Status.IN_PROGRESS,
    )
    unassigned = Booking.objects.filter(machine_type=assigned.machine.machine_type,
                                        status=Booking.Status.REQUESTED, assignments__isnull=True).first()
    farmer = unassigned.farmer
    bill = Bill.objects.get(farmer__name="Ramesh Patel")
    completed = bill.lines.select_related("job__assignment").get().job.assignment
    alternate = Operator.objects.filter(can_operate=assigned.machine.machine_type).exclude(pk=assigned.operator_id).first()
    new_url = reverse("bookings:new")
    responses = {
        "login": Client().get(reverse("login")),
        "bookings-list": office.get(reverse("bookings:list")),
        "booking-new": office.get(new_url),
        "booking-new-errors": office.post(new_url, booking_data(
            farmer, unassigned.machine_type, area_value="0", preferred_to="2000-01-01",
        )),
        "booking-detail-unassigned": office.get(reverse("bookings:detail", args=[unassigned.pk])),
        "booking-detail-clash": office.post(reverse("bookings:assign", args=[unassigned.pk]), assignment_data(assigned, alternate)),
        "booking-detail-assigned": office.get(reverse("bookings:detail", args=[completed.booking_id])),
        "machines-list": office.get(reverse("core:machines")),
        "machine-detail": office.get(reverse("core:machine-detail", args=[assigned.machine_id])),
        "farmers-list": office.get(reverse("core:farmers")),
        "farmer-detail": office.get(reverse("core:farmer-detail", args=[bill.farmer_id])),
        "money-list": office.get(reverse("billing:list")),
        "bill-detail": office.get(reverse("billing:detail", args=[bill.pk])),
        "today": office.get(reverse("home")),
    }
    assert responses["booking-new-errors"].context["form"].errors
    assert f"{assigned.machine} is already booked" in responses["booking-detail-clash"].content.decode()
    target = Path(settings.BASE_DIR) / ".preview/pages"
    target.mkdir(parents=True, exist_ok=True)
    static = Path(settings.BASE_DIR) / "static"
    css = (static / "css/app.css").read_text(encoding="utf-8")
    css = css.replace("../fonts/", f"{(static / 'fonts').as_uri()}/")
    htmx = (static / "js/htmx.min.js").as_uri()
    for name, response in responses.items():
        assert response.status_code == 200, name
        html = response.content.decode().replace(
            '<link rel="stylesheet" href="/static/css/app.css">', f"<style>\n{css}</style>",
        ).replace('src="/static/js/htmx.min.js"', f'src="{htmx}"')
        (target / f"{name}.html").write_text(html, encoding="utf-8")


def test_booking_form_suggests_crops_and_saves_the_crop(office, farmer, machine_type):
    page = office.get(reverse("bookings:new")).content.decode()
    assert 'list="crop-options"' in page and '<option value="Soybean">' in page
    office.post(reverse("bookings:new"), booking_data(farmer, machine_type, crop="Soybean"))
    booking = Booking.objects.get()
    assert booking.crop == "Soybean"
    assert "Soybean" in office.get(reverse("bookings:detail", args=[booking.pk])).content.decode()
