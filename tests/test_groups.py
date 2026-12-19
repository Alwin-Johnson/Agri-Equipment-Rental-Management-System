from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from unittest import mock
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.test import Client
from django.urls import reverse
from django.utils.timezone import localtime

from bookings.forms import GroupForm
from bookings.groups import add_member_booking, assign_group, group_summary
from bookings.models import Assignment, Booking, BookingGroup
from bookings.status import transition
from core.models import Farmer, Machine, Operator
from test_staff_pages import office  # noqa: F401


START = datetime(2026, 7, 1, 6, tzinfo=timezone.utc)
IST = ZoneInfo("Asia/Kolkata")  # the form's naive times are read in the project's time zone


@pytest.fixture
def sarpanch(village):
    return Farmer.objects.create(name="Ramesh Yadav", phone="9000000010", village=village, is_sarpanch=True)


@pytest.fixture
def group(sarpanch, village, machine_type):
    return BookingGroup.objects.create(
        name="Simrol sowing group", sarpanch=sarpanch, village=village,
        machine_type=machine_type, agreed_rate=Decimal("400.00"),
    )


@pytest.fixture
def members(group, village):
    return [
        Farmer.objects.create(name=f"Member {i}", phone=f"90000001{i:02d}", village=village)
        for i in range(3)
    ]


@pytest.fixture
def machine(machine_type):
    return Machine.objects.create(name="Seed drill 1", machine_type=machine_type)


@pytest.fixture
def operator(machine_type):
    operator = Operator.objects.create(name="Operator 1", phone="9000000301", hourly_pay=Decimal("250.00"))
    operator.can_operate.add(machine_type)
    return operator


def add_open_member(group, farmer, acres="1.00"):
    return add_member_booking(
        group, farmer=farmer, area_value=Decimal(acres), area_unit=Booking.AreaUnit.ACRE,
        preferred_from=date(2026, 7, 1), preferred_to=date(2026, 7, 2),
    )


@pytest.fixture
def owner(client, django_user_model, db):
    user = django_user_model.objects.create_user(username="owner-user")
    user.groups.add(Group.objects.get(name="Owner"))
    client.force_login(user)
    return client


@pytest.fixture
def outsider(client, django_user_model, db):
    client.force_login(django_user_model.objects.create_user(username="plain"))
    return client


# Group create and edit

def group_post(**overrides):
    return {
        "name": "Dewas group", "sarpanch": "", "village": "", "machine_type": "",
        "agreed_rate": "350.00", "notes": "",
    } | overrides


def test_owner_sets_agreed_rate(owner, sarpanch, village, machine_type):
    data = group_post(sarpanch=sarpanch.pk, village=village.pk, machine_type=machine_type.pk)
    response = owner.post(reverse("bookings:group-new"), data)
    created = BookingGroup.objects.get(name="Dewas group")
    assert response.status_code == 302
    assert created.agreed_rate == Decimal("350.00")


def test_admin_posted_agreed_rate_is_ignored(office, group):
    data = group_post(
        name="Renamed", sarpanch=group.sarpanch_id, village=group.village_id,
        machine_type=group.machine_type_id, agreed_rate="999.00",
    )
    response = office.post(reverse("bookings:group-edit", args=[group.pk]), data)
    group.refresh_from_db()
    assert response.status_code == 302
    assert group.name == "Renamed"
    assert group.agreed_rate == Decimal("400.00")


def test_admin_sees_agreed_rate_read_only(office, group):
    response = office.get(reverse("bookings:group-edit", args=[group.pk]))
    assert response.status_code == 200
    assert response.context["form"].fields["agreed_rate"].disabled is True
    assert "Only an owner" in response.content.decode()


def test_admin_creates_group_without_rate(office, sarpanch, village, machine_type):
    data = group_post(
        name="Admin group", sarpanch=sarpanch.pk, village=village.pk,
        machine_type=machine_type.pk, agreed_rate="999.00",
    )
    office.post(reverse("bookings:group-new"), data)
    assert BookingGroup.objects.get(name="Admin group").agreed_rate is None


def test_sarpanch_choices_are_sarpanch_farmers_only(sarpanch, village):
    Farmer.objects.create(name="Not a sarpanch", phone="9000000020", village=village)
    form = GroupForm(can_set_rate=True)
    assert list(form.fields["sarpanch"].queryset) == [sarpanch]


# add_member_booking

def test_member_booking_takes_village_and_machine_type_from_group(group, village, machine_type, members):
    booking = add_open_member(group, members[0])
    assert booking.group == group
    assert booking.village == village
    assert booking.machine_type == machine_type
    assert booking.status == Booking.Status.REQUESTED
    assert booking.source == Booking.Source.WALK_IN


def test_member_booking_rejects_missing_machine_type(group, members):
    group.machine_type = None
    group.save()
    with pytest.raises(ValidationError, match="machine type"):
        add_open_member(group, members[0])
    assert not Booking.objects.exists()


# group_summary

def test_summary_excludes_cancelled_and_uses_agreed_rate(group, members):
    kept = add_open_member(group, members[0], acres="2.00")
    cancelled = add_open_member(group, members[1], acres="5.00")
    transition(cancelled, Booking.Status.CANCELLED)

    summary = group_summary(group)
    assert summary["member_count"] == 1
    assert summary["total_acres"] == Decimal("2.00")
    assert summary["agreed_total"] == Decimal("800.00")
    assert summary["normal_total"] == Decimal("1000.00")
    assert summary["agreed_total"] < summary["normal_total"]
    assert summary["savings"] == Decimal("200.00")
    assert {booking.pk for booking, _ in summary["members"]} == {kept.pk, cancelled.pk}


# assign_group

@pytest.mark.usefixtures("rained_village")
def test_assign_group_schedules_back_to_back_with_travel_gap(group, members, machine, operator):
    bookings = [add_open_member(group, farmer) for farmer in members]

    assignments = assign_group(group, machine=machine, operator=operator, start=START, travel_minutes=15)

    assert len(assignments) == 3
    ordered = Assignment.objects.filter(booking__in=bookings).order_by("slot")
    slots = [(a.slot.lower, a.slot.upper) for a in ordered]
    assert slots[0] == (START, START + timedelta(hours=1))
    for (_, previous_end), (next_start, _) in zip(slots, slots[1:]):
        assert next_start - previous_end == timedelta(minutes=15)
    for booking in bookings:
        booking.refresh_from_db()
        assert booking.status == Booking.Status.SCHEDULED
        assert booking.active_assignment is not None


@pytest.mark.usefixtures("rained_village")
def test_assign_group_slot_length_follows_acres(group, members, machine, operator):
    booking = add_open_member(group, members[0], acres="2.50")
    (assignment,) = assign_group(group, machine=machine, operator=operator, start=START)
    assert assignment.slot.upper - assignment.slot.lower == timedelta(hours=2, minutes=30)
    assert booking.pk == assignment.booking_id


@pytest.mark.usefixtures("rained_village")
def test_assign_group_skips_scheduled_and_cancelled(group, members, machine, operator, machine_type):
    open_booking = add_open_member(group, members[0])
    scheduled = add_open_member(group, members[1])
    cancelled = add_open_member(group, members[2])
    other_machine = Machine.objects.create(name="Other drill", machine_type=machine_type)
    other_operator = Operator.objects.create(name="Other", phone="9000000302", hourly_pay=Decimal("250.00"))
    Assignment.objects.create(
        booking=scheduled, machine=other_machine, operator=other_operator,
        slot=(START - timedelta(days=1), START - timedelta(days=1) + timedelta(hours=1)),
    )
    transition(scheduled, Booking.Status.SCHEDULED)
    transition(cancelled, Booking.Status.CANCELLED)

    assignments = assign_group(group, machine=machine, operator=operator, start=START)

    assert [a.booking_id for a in assignments] == [open_booking.pk]
    assert Assignment.objects.filter(booking=scheduled).count() == 1
    assert Assignment.objects.filter(booking=cancelled).count() == 0


def test_assign_group_clash_saves_nothing(group, members, machine, operator, village, machine_type):
    bookings = [add_open_member(group, farmer) for farmer in members]
    blocker_farmer = Farmer.objects.create(name="Blocker", phone="9000000400", village=village)
    blocker = add_member_booking(
        group, farmer=blocker_farmer, area_value=Decimal("1"), area_unit=Booking.AreaUnit.ACRE,
        preferred_from=date(2026, 7, 1), preferred_to=date(2026, 7, 2), machine_type=machine_type,
    )
    blocking = Assignment.objects.create(
        booking=blocker, machine=machine, operator=Operator.objects.create(
            name="Blocking op", phone="9000000401", hourly_pay=Decimal("250.00"),
        ), slot=(START + timedelta(minutes=100), START + timedelta(minutes=120)),
    )

    with pytest.raises(ValidationError, match="Nothing was scheduled"):
        assign_group(group, machine=machine, operator=operator, start=START, travel_minutes=15)

    assert Assignment.objects.filter(machine=machine, is_active=True).count() == 1
    assert Assignment.objects.get(machine=machine, is_active=True) == blocking
    for booking in bookings:
        booking.refresh_from_db()
        assert booking.status == Booking.Status.REQUESTED
        assert booking.active_assignment is None


@pytest.mark.usefixtures("rained_village")
def test_assign_group_notifies_once_per_booking_after_commit(group, members, machine, operator, django_capture_on_commit_callbacks):
    for farmer in members:
        add_open_member(group, farmer)
    with mock.patch("bookings.groups.notify") as notify, django_capture_on_commit_callbacks(execute=True):
        assign_group(group, machine=machine, operator=operator, start=START)
        assert notify.call_count == 0
    assert notify.call_count == 3
    keys = [call.kwargs["template_key"] for call in notify.call_args_list]
    assert len(set(keys)) == 3
    assert all(key.startswith("booking_confirmed:") for key in keys)


# Views

def test_group_pages_for_office_and_owner(office, owner, group):
    for client in (office, owner):
        assert client.get(reverse("bookings:group-list")).status_code == 200
        assert client.get(reverse("bookings:group-detail", args=[group.pk])).status_code == 200
        assert client.get(reverse("bookings:group-new")).status_code == 200
        assert client.get(reverse("bookings:group-edit", args=[group.pk])).status_code == 200


def test_group_pages_refuse_others(outsider, group):
    urls = [
        reverse("bookings:group-list"), reverse("bookings:group-detail", args=[group.pk]),
        reverse("bookings:group-new"), reverse("bookings:group-edit", args=[group.pk]),
    ]
    anonymous = Client()
    for url in urls:
        assert anonymous.get(url).status_code == 302
        assert outsider.get(url).status_code == 403


def test_add_member_via_post(office, group, members):
    response = office.post(reverse("bookings:group-add-member", args=[group.pk]), {
        "farmer": members[0].pk, "area_value": "2", "area_unit": "ACRE",
        "village": "", "machine_type": "", "preferred_from": "2026-07-01",
        "preferred_to": "2026-07-03", "notes": "",
    })
    assert response.status_code == 302
    booking = Booking.objects.get(farmer=members[0])
    assert booking.group == group
    assert booking.status == Booking.Status.REQUESTED


@pytest.mark.usefixtures("rained_village")
def test_assign_all_via_post(office, group, members, machine, operator):
    for farmer in members:
        add_open_member(group, farmer)
    response = office.post(reverse("bookings:group-assign", args=[group.pk]), {
        "machine": machine.pk, "operator": operator.pk, "start": "2026-07-01T06:00", "travel_minutes": "15",
    })
    assert response.status_code == 302
    assert Booking.objects.filter(group=group, status=Booking.Status.SCHEDULED).count() == 3


def test_assign_all_clash_shows_error_not_500(office, group, members, machine, operator, machine_type):
    add_open_member(group, members[0])
    blocker = add_member_booking(
        group, farmer=members[1], area_value=Decimal("1"), area_unit=Booking.AreaUnit.ACRE,
        preferred_from=date(2026, 7, 1), preferred_to=date(2026, 7, 2),
    )
    Assignment.objects.create(
        booking=blocker, machine=machine, operator=operator,
        slot=(datetime(2026, 7, 1, 6, tzinfo=IST), datetime(2026, 7, 1, 9, tzinfo=IST)),
    )
    blocker.refresh_from_db()
    response = office.post(reverse("bookings:group-assign", args=[group.pk]), {
        "machine": machine.pk, "operator": operator.pk, "start": "2026-07-01T06:00", "travel_minutes": "0",
    })
    assert response.status_code == 200
    assert "Nothing was scheduled" in response.content.decode()
    assert Booking.objects.filter(group=group, status=Booking.Status.SCHEDULED).count() == 0


# Templates

def test_bookings_list_links_to_groups(office):
    response = office.get(reverse("bookings:list"))
    assert reverse("bookings:group-list") in response.content.decode()


def test_booking_detail_links_its_group(office, group, members):
    booking = add_open_member(group, members[0])
    response = office.get(reverse("bookings:detail", args=[booking.pk]))
    assert reverse("bookings:group-detail", args=[group.pk]) in response.content.decode()


# Transactional tests run after the rest of the suite, and the flush they do removes the role groups,
# so this test creates the Admin group it needs itself.
@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("rained_village")
def test_assign_all_post_works_outside_an_outer_transaction(client, django_user_model, group, members, machine, operator):
    # Real requests run in autocommit (no ATOMIC_REQUESTS), so the locking read must sit inside assign_group's own transaction.
    user = django_user_model.objects.create_user(username="office-tx")
    user.groups.add(Group.objects.get_or_create(name="Admin")[0])
    client.force_login(user)
    for farmer in members:
        add_open_member(group, farmer)
    response = client.post(reverse("bookings:group-assign", args=[group.pk]), {
        "machine": machine.pk, "operator": operator.pk, "start": "2026-07-01T06:00", "travel_minutes": "15",
    })
    assert response.status_code == 302
    assert Booking.objects.filter(group=group, status=Booking.Status.SCHEDULED).count() == 3


@pytest.mark.usefixtures("rained_village")
def test_back_to_back_run_wraps_to_next_morning(group, members, machine, operator):
    bookings = [add_open_member(group, farmer, acres="6.00") for farmer in members]
    assign_group(group, machine=machine, operator=operator, start=datetime(2026, 7, 1, 14, tzinfo=IST))
    slots = [
        (localtime(a.slot.lower), localtime(a.slot.upper))
        for a in Assignment.objects.filter(booking__in=bookings).order_by("slot")
    ]
    assert slots == [
        (datetime(2026, 7, 1, 14, tzinfo=IST), datetime(2026, 7, 1, 20, tzinfo=IST)),
        (datetime(2026, 7, 2, 6, tzinfo=IST), datetime(2026, 7, 2, 12, tzinfo=IST)),
        (datetime(2026, 7, 2, 12, tzinfo=IST), datetime(2026, 7, 2, 18, tzinfo=IST)),
    ]


@pytest.mark.usefixtures("rained_village")
def test_start_before_opening_moves_to_six(group, members, machine, operator):
    add_open_member(group, members[0])
    (assignment,) = assign_group(group, machine=machine, operator=operator, start=datetime(2026, 7, 1, 5, tzinfo=IST))
    assert localtime(assignment.slot.lower) == datetime(2026, 7, 1, 6, tzinfo=IST)


@pytest.mark.usefixtures("rained_village")
def test_booking_longer_than_a_working_day_is_refused(group, members, machine, operator):
    booking = add_open_member(group, members[0], acres="15.00")
    with pytest.raises(ValidationError, match=f"Booking {booking.pk} .*longer than one working day"):
        assign_group(group, machine=machine, operator=operator, start=START)
    assert not Assignment.objects.exists()
    booking.refresh_from_db()
    assert booking.status == Booking.Status.REQUESTED
