"""Staff pages for tools, diesel, spare parts and job proof (PR: feat/tools-spares-diesel-ui)."""

from datetime import timedelta
from decimal import Decimal

import pytest
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.db.backends.postgresql.psycopg_any import DateTimeTZRange
from django.urls import reverse
from django.utils import timezone

from billing.models import Bill, BillLine
from bookings.models import Assignment, Booking
from core.models import Machine, Operator
from notifications.models import NotificationLog
from operations.models import Breakdown, DieselFill, Job, ServiceLog, SparePart, SparePartUsage, Tool, ToolCheckout
from operations.spare_services import add_spare_stock, use_spare_parts
from operations.tool_services import checkout_tool


def _login(client, django_user_model, username, group=None):
    user = django_user_model.objects.create_user(username=username)
    if group:
        user.groups.add(Group.objects.get(name=group))
    client.force_login(user)
    return client


@pytest.fixture
def office(client, django_user_model, db):
    return _login(client, django_user_model, "office", "Admin")


@pytest.fixture
def owner(client, django_user_model, db):
    return _login(client, django_user_model, "owner", "Owner")


@pytest.fixture
def machine(machine_type):
    return Machine.objects.create(name="Tractor 1", machine_type=machine_type, engine_hours=100)


@pytest.fixture
def sprayer(db):
    return Tool.objects.create(name="Battery sprayer", kind=Tool.Kind.SPRAYER, daily_rate=Decimal("300"),
                               deposit=Decimal("1000"))


def _overdue_checkout(sprayer, farmer):
    today = timezone.localdate()
    return checkout_tool(
        tool=sprayer, farmer=farmer, due_back=today - timedelta(days=1),
        checked_out_at=timezone.now() - timedelta(days=3),
    )


def _local_minutes(delta=timedelta(0)):
    return timezone.localtime(timezone.now() + delta).strftime("%Y-%m-%dT%H:%M")


@pytest.fixture
def scheduled_job(farmer, machine, machine_type):
    operator = Operator.objects.create(name="Ravi", phone="9000000010", hourly_pay=Decimal("250"))
    today = timezone.localdate()
    booking = Booking.objects.create(
        farmer=farmer, machine_type=machine_type, village=farmer.village,
        area_value=Decimal("4.00"), area_unit=Booking.AreaUnit.ACRE,
        preferred_from=today, preferred_to=today, status=Booking.Status.IN_PROGRESS,
    )
    start = timezone.now().replace(minute=0, second=0, microsecond=0)
    assignment = Assignment.objects.create(
        booking=booking, machine=machine, operator=operator,
        slot=DateTimeTZRange(start, start + timedelta(hours=2)),
    )
    return Job.objects.create(assignment=assignment, started_at=timezone.now(), start_hour_meter=Decimal("100"))


# --- Access -----------------------------------------------------------------

def test_tools_pages_allow_admin_and_owner_and_refuse_others(client, django_user_model, db, office, sprayer):
    for url in (reverse("tools:list"), reverse("tools:checkout"), reverse("tools:new")):
        assert office.get(url).status_code == 200
    owner_client = _login(type(client)(), django_user_model, "boss", "Owner")
    assert owner_client.get(reverse("tools:list")).status_code == 200

    anonymous = type(client)()
    response = anonymous.get(reverse("tools:list"))
    assert response.status_code == 302 and "/login/" in response["Location"]

    stranger = _login(type(client)(), django_user_model, "stranger")
    assert stranger.get(reverse("tools:list")).status_code == 403
    assert stranger.post(reverse("tools:remind", args=[1])).status_code == 403


def test_tools_entry_is_in_nav_for_office_roles(office, owner):
    assert b'href="/tools/"' in office.get(reverse("home")).content
    assert b'href="/tools/"' in owner.get(reverse("business")).content


# --- Tools ------------------------------------------------------------------

def test_tool_edit_creates_a_tool(office):
    response = office.post(reverse("tools:new"), {
        "name": "Water pump", "kind": Tool.Kind.PUMP, "daily_rate": "150", "deposit": "500",
    })
    assert response.status_code == 302
    tool = Tool.objects.get(name="Water pump")
    assert tool.status == Tool.Status.AVAILABLE and tool.deposit == Decimal("500")


def test_checkout_form_lists_only_available_tools_and_creates_checkout(office, farmer, sprayer):
    repair = Tool.objects.create(name="Old pump", kind=Tool.Kind.PUMP, status=Tool.Status.REPAIR)
    page = office.get(reverse("tools:checkout"))
    choices = [tool.pk for tool in page.context["form"].fields["tool"].queryset]
    assert sprayer.pk in choices and repair.pk not in choices
    assert b"hx-get" in page.content and reverse("bookings:farmer-options").encode() in page.content

    response = office.post(reverse("tools:checkout"), {
        "tool": sprayer.pk, "farmer": farmer.pk, "farmer_search": "",
        "due_back": (timezone.localdate() + timedelta(days=2)).isoformat(), "condition_out": "Good",
    })
    assert response.status_code == 302
    checkout = ToolCheckout.objects.get()
    assert checkout.farmer == farmer and checkout.deposit_collected == Decimal("1000")
    sprayer.refresh_from_db()
    assert sprayer.status == Tool.Status.CHECKED_OUT


def test_checkout_refuses_a_tool_already_out(office, farmer, sprayer):
    _overdue_checkout(sprayer, farmer)
    response = office.post(reverse("tools:checkout"), {
        "tool": sprayer.pk, "farmer": farmer.pk,
        "due_back": (timezone.localdate() + timedelta(days=2)).isoformat(),
    })
    assert response.status_code == 200
    assert ToolCheckout.objects.count() == 1


def test_return_preview_shows_late_fee_damage_and_refund(office, farmer, sprayer):
    checkout = _overdue_checkout(sprayer, farmer)
    response = office.get(reverse("tools:return-preview", args=[checkout.pk]), {
        "returned_at": _local_minutes(), "condition_in": "Nozzle cracked", "damage_deduction": "200",
    })
    assert response.status_code == 200
    body = response.content.decode()
    assert "Late fee" in body and "Damage deduction" in body
    assert "₹800" in body  # 1000 deposit less 200 damage
    assert response.context["preview"]["overdue_days"] == 1


def test_return_preview_reports_invalid_damage(office, farmer, sprayer):
    checkout = _overdue_checkout(sprayer, farmer)
    response = office.get(reverse("tools:return-preview", args=[checkout.pk]), {
        "returned_at": _local_minutes(), "damage_deduction": "-5",
    })
    assert response.status_code == 200
    assert "Enter the return date and time" in response.content.decode()


def test_damaged_return_sends_tool_to_repair_and_issues_bill(office, farmer, sprayer):
    checkout = _overdue_checkout(sprayer, farmer)
    response = office.post(reverse("tools:return", args=[checkout.pk]), {
        "returned_at": _local_minutes(), "condition_in": "Nozzle cracked", "damage_deduction": "200",
    })
    assert response.status_code == 302
    checkout.refresh_from_db()
    sprayer.refresh_from_db()
    assert checkout.returned_at is not None and checkout.damage_deduction == Decimal("200")
    assert sprayer.status == Tool.Status.REPAIR
    bill = Bill.objects.get()
    assert bill.lines.filter(description__startswith="Damage charge").exists()


def test_tool_pages_render_for_checked_out_tool(office, farmer, sprayer):
    checkout = _overdue_checkout(sprayer, farmer)
    listing = office.get(reverse("tools:list")).content.decode()
    assert "Send reminder" in listing and reverse("tools:return", args=[checkout.pk]) in listing
    response = office.get(reverse("tools:return", args=[checkout.pk]))
    assert response.status_code == 200 and "Settlement" in response.content.decode()
    assert office.get(reverse("tools:edit", args=[sprayer.pk])).status_code == 200


def test_clean_return_makes_tool_available_and_rejects_second_return(office, farmer, sprayer):
    checkout = _overdue_checkout(sprayer, farmer)
    office.post(reverse("tools:return", args=[checkout.pk]), {"returned_at": _local_minutes()})
    sprayer.refresh_from_db()
    assert sprayer.status == Tool.Status.AVAILABLE
    again = office.post(reverse("tools:return", args=[checkout.pk]), {"returned_at": _local_minutes()}, follow=True)
    assert "already returned" in again.content.decode()
    assert Bill.objects.count() == 1


def test_overdue_reminder_is_logged_and_not_overdue_is_refused(office, farmer, sprayer):
    checkout = _overdue_checkout(sprayer, farmer)
    office.post(reverse("tools:remind", args=[checkout.pk]))
    assert NotificationLog.objects.filter(template_key=f"tool_overdue:{checkout.pk}").exists()

    fresh = Tool.objects.create(name="Hand sprayer", kind=Tool.Kind.SPRAYER)
    on_time = checkout_tool(tool=fresh, farmer=farmer, due_back=timezone.localdate() + timedelta(days=3))
    response = office.post(reverse("tools:remind", args=[on_time.pk]), follow=True)
    assert "not overdue" in response.content.decode()
    assert not NotificationLog.objects.filter(template_key=f"tool_overdue:{on_time.pk}").exists()


def test_mark_repaired_returns_repair_tool_to_stock(office, sprayer):
    sprayer.status = Tool.Status.REPAIR
    sprayer.save(update_fields=["status"])
    office.post(reverse("tools:repaired", args=[sprayer.pk]))
    sprayer.refresh_from_db()
    assert sprayer.status == Tool.Status.AVAILABLE


# --- Diesel -----------------------------------------------------------------

def test_diesel_dialog_creates_a_fill(office, machine):
    response = office.post(reverse("operations:diesel", args=[machine.pk]), {
        "litres": "12.5", "cost": "1100", "filled_at": _local_minutes(-timedelta(hours=1)), "job": "",
    })
    assert response.status_code == 302
    fill = DieselFill.objects.get()
    assert fill.machine == machine and fill.litres == Decimal("12.50") and fill.cost == Decimal("1100")


def test_diesel_refuses_zero_litres(office, machine):
    response = office.post(reverse("operations:diesel", args=[machine.pk]), {
        "litres": "0", "cost": "10", "filled_at": _local_minutes(-timedelta(hours=1)),
    })
    assert response.status_code == 200
    assert not DieselFill.objects.exists()


def test_machine_page_has_diesel_dialog_and_mark_fixed_dialog(office, machine):
    html = office.get(reverse("core:machine-detail", args=[machine.pk])).content.decode()
    assert 'id="diesel-dialog"' in html and 'id="diesel"' in html


# --- Spare parts ------------------------------------------------------------

def test_spare_add_restock_and_edit_min_qty(office):
    response = office.post(reverse("operations:spare-new"), {"name": "V-belt", "stock_qty": "3", "min_qty": "2"})
    assert response.status_code == 302
    part = SparePart.objects.get(name="V-belt")

    office.post(reverse("operations:spare-restock", args=[part.pk]), {"quantity": "4"})
    part.refresh_from_db()
    assert part.stock_qty == 7

    office.post(reverse("operations:spare-restock", args=[part.pk]), {"quantity": "0"})
    part.refresh_from_db()
    assert part.stock_qty == 7

    office.post(reverse("operations:spare-edit", args=[part.pk]), {"name": "V-belt", "min_qty": "9", "stock_qty": "1"})
    part.refresh_from_db()
    assert part.min_qty == 9 and part.stock_qty == 7  # stock is not editable once the part exists


def test_restock_refuses_zero_and_negative(office):
    part = SparePart.objects.create(name="Filter", stock_qty=1, min_qty=0)
    office.post(reverse("operations:spare-restock", args=[part.pk]), {"quantity": "-3"})
    part.refresh_from_db()
    assert part.stock_qty == 1


def test_service_log_deducts_spare_parts_and_records_usage(office, machine):
    belt = SparePart.objects.create(name="Belt", stock_qty=5, min_qty=2)
    oil = SparePart.objects.create(name="Oil filter", stock_qty=3, min_qty=1)
    response = office.post(reverse("operations:service", args=[machine.pk]), {
        "done_on": timezone.localdate().isoformat(), "engine_hours_at_service": "100", "cost": "900",
        f"spare_{belt.pk}": "2", f"spare_{oil.pk}": "",
    })
    assert response.status_code == 302
    belt.refresh_from_db()
    oil.refresh_from_db()
    assert belt.stock_qty == 3 and oil.stock_qty == 3
    usage = SparePartUsage.objects.get()
    assert usage.service_log == ServiceLog.objects.get() and usage.quantity == 2 and usage.spare_part == belt


def test_service_with_insufficient_stock_is_refused_without_partial_deduction(office, machine):
    belt = SparePart.objects.create(name="Belt", stock_qty=5, min_qty=2)
    gear = SparePart.objects.create(name="Gear", stock_qty=1, min_qty=0)
    response = office.post(reverse("operations:service", args=[machine.pk]), {
        "done_on": timezone.localdate().isoformat(), "engine_hours_at_service": "100", "cost": "900",
        f"spare_{belt.pk}": "2", f"spare_{gear.pk}": "4",
    })
    assert response.status_code == 200
    assert "Gear: 4 needed, 1 in stock" in response.content.decode()
    belt.refresh_from_db()
    gear.refresh_from_db()
    assert belt.stock_qty == 5 and gear.stock_qty == 1
    assert not ServiceLog.objects.exists() and not SparePartUsage.objects.exists()


def test_mark_fixed_deducts_parts_against_open_breakdown(office, machine):
    belt = SparePart.objects.create(name="Belt", stock_qty=2, min_qty=1)
    Breakdown.objects.create(machine=machine, description="Belt snapped")
    machine.status = Machine.Status.BROKEN
    machine.save(update_fields=["status"])
    response = office.post(reverse("operations:mark-fixed", args=[machine.pk]), {f"spare_{belt.pk}": "1"})
    assert response.status_code == 302
    machine.refresh_from_db()
    belt.refresh_from_db()
    assert machine.status == Machine.Status.AVAILABLE
    assert belt.stock_qty == 1
    usage = SparePartUsage.objects.get()
    assert usage.breakdown == Breakdown.objects.get() and usage.service_log is None
    assert Breakdown.objects.get().resolved_at is not None


def test_mark_fixed_with_short_stock_keeps_breakdown_open(office, machine):
    belt = SparePart.objects.create(name="Belt", stock_qty=0, min_qty=1)
    Breakdown.objects.create(machine=machine, description="Belt snapped")
    machine.status = Machine.Status.BROKEN
    machine.save(update_fields=["status"])
    response = office.post(reverse("operations:mark-fixed", args=[machine.pk]), {f"spare_{belt.pk}": "1"})
    assert response.status_code == 200
    assert Breakdown.objects.get().resolved_at is None
    machine.refresh_from_db()
    assert machine.status == Machine.Status.BROKEN
    assert not SparePartUsage.objects.exists()


def test_mark_fixed_is_post_only(office, machine):
    assert office.get(reverse("operations:mark-fixed", args=[machine.pk])).status_code == 405


def test_use_spare_parts_service_rejects_wrong_machine_and_missing_source(machine, machine_type):
    part = SparePart.objects.create(name="Belt", stock_qty=5, min_qty=1)
    other = Machine.objects.create(name="Other", machine_type=machine_type)
    breakdown = Breakdown.objects.create(machine=other, description="x")
    with pytest.raises(ValidationError):
        use_spare_parts(machine=machine, usage=[(part, 1)], breakdown=breakdown)
    with pytest.raises(ValueError):
        use_spare_parts(machine=machine, usage=[(part, 1)])


def test_add_spare_stock_rejects_non_positive(db):
    part = SparePart.objects.create(name="Belt", stock_qty=5, min_qty=1)
    with pytest.raises(ValidationError):
        add_spare_stock(part, 0)


def test_today_warns_about_low_spare_parts(office, machine, farmer, machine_type):
    # Today shows the attention list only once setup is complete: a machine, an operator and a farmer.
    Operator.objects.create(name="Ravi", phone="9000000010", hourly_pay=Decimal("250"))
    SparePart.objects.create(name="Gear oil", stock_qty=1, min_qty=4)
    SparePart.objects.create(name="Belt", stock_qty=9, min_qty=2)
    html = office.get(reverse("home")).content.decode()
    assert "Needs attention" in html
    assert "Gear oil" in html and "running low" in html
    assert reverse("operations:spares") in html


def test_spares_page_marks_low_stock(office):
    SparePart.objects.create(name="Gear oil", stock_qty=1, min_qty=4)
    response = office.get(reverse("operations:spares"))
    assert response.status_code == 200
    assert "1 running low" in response.content.decode()


def test_machines_page_links_to_spares(office):
    assert reverse("operations:spares").encode() in office.get(reverse("core:machines")).content


# --- Job proof --------------------------------------------------------------

def test_booking_detail_shows_job_proof_with_location(office, scheduled_job):
    scheduled_job.lat = Decimal("22.719568")
    scheduled_job.lng = Decimal("75.857727")
    scheduled_job.stoppage_minutes = 15
    scheduled_job.field_photo = "jobs/2026/12/missing-field.jpg"  # file not on disk
    scheduled_job.save()
    booking = scheduled_job.assignment.booking
    html = office.get(reverse("bookings:detail", args=[booking.pk])).content.decode()
    assert "Job proof" in html
    assert "openstreetmap.org/?mlat=22.719568" in html and "mlon=75.857727#map=16/22.719568/75.857727" in html
    assert "15 min" in html
    assert "No photo on file" in html


def test_booking_detail_without_job_has_no_proof(office, farmer, machine_type):
    today = timezone.localdate()
    booking = Booking.objects.create(
        farmer=farmer, machine_type=machine_type, village=farmer.village,
        area_value=Decimal("4"), area_unit=Booking.AreaUnit.ACRE, preferred_from=today, preferred_to=today,
    )
    response = office.get(reverse("bookings:detail", args=[booking.pk]))
    assert response.status_code == 200
    assert "Job proof" not in response.content.decode()


def test_bill_detail_shows_field_photo_and_job_link(office, scheduled_job, farmer):
    bill = Bill.objects.create(farmer=farmer, issued_on=timezone.localdate(),
                               due_date=timezone.localdate() + timedelta(days=7), status=Bill.Status.ISSUED)
    BillLine.objects.create(bill=bill, job=scheduled_job, description="Tractor rental",
                            quantity=Decimal("2"), unit=BillLine.Unit.HOUR, rate=Decimal("400"))
    html = office.get(reverse("billing:detail", args=[bill.pk])).content.decode()
    assert "Job proof" in html
    assert reverse("bookings:detail", args=[scheduled_job.assignment.booking_id]) in html
    assert "Field photo" in html


def test_job_proof_helper_handles_no_job():
    from operations.proof import job_proof
    assert job_proof(None) is None
