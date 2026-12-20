from datetime import date
from decimal import Decimal

import pytest
from django.contrib.auth.models import Group
from django.urls import reverse

from bookings.models import Booking
from core.models import FarmField


@pytest.fixture
def office(client, django_user_model, db):
    group, _ = Group.objects.get_or_create(name="Admin")
    Group.objects.get_or_create(name="Owner")
    user = django_user_model.objects.create_user(username="office")
    user.groups.add(group)
    client.force_login(user)
    return client


def book(farmer, machine_type, value="12", unit=Booking.AreaUnit.BIGHA):
    return Booking.objects.create(
        farmer=farmer, machine_type=machine_type, village=farmer.village, area_value=Decimal(value), area_unit=unit,
        preferred_from=date(2026, 6, 20), preferred_to=date(2026, 6, 25),
    )


def test_a_field_is_saved_once_in_acres_and_reused(farmer, machine_type):
    first, second = book(farmer, machine_type), book(farmer, machine_type)
    field = FarmField.objects.get()
    assert first.field == second.field == field
    assert (field.area_value, field.area_unit, field.area_acres) == (Decimal("12"), "BIGHA", Decimal("7.44"))

    other = book(farmer, machine_type, "3", Booking.AreaUnit.ACRE)
    assert FarmField.objects.count() == 2 and other.field != field


def test_booking_form_offers_saved_fields_that_fill_village_and_area(office, farmer, machine_type):
    book(farmer, machine_type)
    options = office.get(reverse("bookings:saved-field-options"), {"farmer": farmer.pk}).content.decode()
    assert "Simrol" in options and "12 bigha (7.44 acres)" in options

    form = office.get(reverse("bookings:new"), {
        "farmer": farmer.pk, "village": farmer.village_id, "area_value": "12.00", "area_unit": "BIGHA",
    }).context["form"]
    assert form["area_value"].value() == "12.00" and form["area_unit"].value() == "BIGHA"
    assert len(form.fields["saved_field"].widget.choices) == 2


def test_editing_a_booking_has_no_saved_field_picker(office, farmer, machine_type):
    booking = book(farmer, machine_type)
    assert "saved_field" not in office.get(reverse("bookings:edit", args=[booking.pk])).context["form"].fields
