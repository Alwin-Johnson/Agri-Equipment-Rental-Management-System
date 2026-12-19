from datetime import date, datetime, timedelta
from decimal import Decimal
from itertools import count
from unittest import mock
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.db.backends.postgresql.psycopg_any import DateTimeTZRange
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from bookings.groups import assign_group
from bookings.models import Assignment, Booking, BookingGroup
from bookings.scheduler import next_in_queue, no_proposal_message, propose
from bookings.travel import distance_km, machine_origin, travel_minutes, travel_note
from core.models import District, Farmer, Machine, MachineType, Operator, Village
from test_staff_pages import office  # noqa: F401


IST = ZoneInfo("Asia/Kolkata")
DAY = date(2026, 7, 1)
NOW = datetime(2026, 6, 30, 22, 0, tzinfo=IST)  # the night before DAY, so every test searches from DAY 06:00
FARMER_NUMBERS = count(1)
SOON = timezone.localdate() + timedelta(days=3)  # view tests use the real clock, so their bookings must be in the future


def at(hour, minute=0, day=DAY):
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=IST)


@pytest.fixture
def indore(db):
    return District.objects.create(name="Indore", bigha_to_acre=Decimal("0.6198"))


def make_village(district, name, lat=None, lng=None):
    coords = {} if lat is None else {"lat": Decimal(lat), "lng": Decimal(lng)}
    return Village.objects.create(name=name, district=district, **coords)


@pytest.fixture
def simrol(indore):
    return make_village(indore, "Simrol", "22.5189", "75.9237")


@pytest.fixture
def mhow(indore):
    return make_village(indore, "Mhow", "22.5524", "75.7565")


@pytest.fixture
def tractor(db):
    return MachineType.objects.create(
        name="Tractor + Rotavator", code="tractor", billing_unit=MachineType.BillingUnit.HOUR, rate=Decimal("1000"),
    )


@pytest.fixture
def make_machine(tractor):
    def create(name, base=None, status=Machine.Status.AVAILABLE):
        return Machine.objects.create(name=name, machine_type=tractor, base_village=base, status=status)

    return create


@pytest.fixture
def make_operator(tractor):
    def create(name):
        operator = Operator.objects.create(name=name, phone=f"9200000{next(FARMER_NUMBERS):03d}", hourly_pay=Decimal("250"))
        operator.can_operate.add(tractor)
        return operator

    return create


@pytest.fixture
def make_booking(tractor):
    def create(village, *, days=(DAY, DAY), machine_type=None, acres="1.00"):
        number = next(FARMER_NUMBERS)
        farmer = Farmer.objects.create(name=f"Farmer {number}", phone=f"9100000{number:03d}", village=village)
        return Booking.objects.create(
            farmer=farmer, machine_type=machine_type or tractor, village=village,
            area_value=Decimal(acres), area_unit=Booking.AreaUnit.ACRE,
            preferred_from=days[0], preferred_to=days[1],
        )

    return create


@pytest.fixture
def place(make_booking):
    """Put a booking on a machine and operator for a time. Returns the Assignment."""
    def create(booking_village, machine, operator, start, end, travel=0):
        booking = make_booking(booking_village)
        return Assignment.objects.create(
            booking=booking, machine=machine, operator=operator,
            slot=DateTimeTZRange(start, end), travel_minutes=travel,
        )

    return create


# --- distance and travel time --------------------------------------------------------------


def test_distance_between_indore_and_mhow_is_about_21_km(indore):
    indore_village = make_village(indore, "Indore Town", "22.7196", "75.8577")
    mhow = make_village(indore, "Mhow", "22.5524", "75.7565")
    assert abs(distance_km(indore_village, mhow) - Decimal("21")) < Decimal("0.5")


def test_same_village_is_zero_and_missing_coordinates_give_none(indore, simrol):
    no_coords = make_village(indore, "Unmapped")
    assert distance_km(simrol, simrol) == 0
    assert distance_km(simrol, no_coords) is None
    assert distance_km(no_coords, simrol) is None


def test_travel_minutes_round_up_to_five(simrol, mhow):
    with mock.patch("bookings.travel.distance_km", return_value=Decimal("7.40")):
        assert travel_minutes(simrol, mhow) == 20  # 17.76 minutes, up to 18, up to 20
    with mock.patch("bookings.travel.distance_km", return_value=Decimal("25.00")):
        assert travel_minutes(simrol, mhow) == 60


def test_travel_minutes_same_village_is_zero_and_unknown_is_none(indore, simrol):
    unmapped = make_village(indore, "Unmapped")
    assert travel_minutes(simrol, simrol) == 0
    assert travel_minutes(simrol, unmapped) is None


def test_machine_origin_uses_previous_same_day_job(make_machine, make_operator, place, simrol, mhow):
    machine = make_machine("Tractor 1", base=simrol)
    operator = make_operator("Operator 1")
    place(mhow, machine, operator, at(8), at(10))
    assert machine_origin(machine, at(14)) == mhow


def test_machine_origin_ignores_inactive_and_other_days(make_machine, make_operator, place, simrol, mhow):
    machine = make_machine("Tractor 1", base=simrol)
    operator = make_operator("Operator 1")
    inactive = place(mhow, machine, operator, at(8), at(10))
    inactive.is_active = False
    inactive.save(update_fields=["is_active"])
    place(mhow, machine, operator, at(8, day=DAY - timedelta(days=1)), at(10, day=DAY - timedelta(days=1)))
    assert machine_origin(machine, at(14)) == simrol


def test_machine_origin_falls_back_to_base_village(make_machine, simrol):
    assert machine_origin(make_machine("Tractor 1", base=simrol), at(14)) == simrol
    assert machine_origin(make_machine("Tractor 2"), at(14)) is None


def test_travel_note_text(simrol):
    assert travel_note(20, Decimal("7.40"), simrol) == "Travel: 20 min (7.4 km from Simrol)"


# --- assign view -----------------------------------------------------------------------------


def assign_data(machine, operator, start, end, travel):
    return {
        "machine": machine.pk, "operator": operator.pk,
        "start": start.strftime("%Y-%m-%dT%H:%M"), "end": end.strftime("%Y-%m-%dT%H:%M"),
        "travel_minutes": travel,
    }


def test_blank_travel_is_worked_out_and_saved(office, make_booking, make_machine, make_operator, simrol, mhow):
    booking = make_booking(mhow)
    machine = make_machine("Tractor 1", base=simrol)
    operator = make_operator("Operator 1")
    response = office.post(reverse("bookings:assign", args=[booking.pk]), assign_data(machine, operator, at(8, 30), at(9, 30), ""))
    assert response.status_code == 302
    assert booking.assignments.get().travel_minutes == travel_minutes(simrol, mhow)


@pytest.mark.parametrize("typed", [0, 5])
def test_typed_travel_wins(office, make_booking, make_machine, make_operator, simrol, mhow, typed):
    booking = make_booking(mhow)
    machine = make_machine("Tractor 1", base=simrol)
    operator = make_operator("Operator 1")
    response = office.post(reverse("bookings:assign", args=[booking.pk]), assign_data(machine, operator, at(8, 30), at(9, 30), typed))
    assert response.status_code == 302
    assert booking.assignments.get().travel_minutes == typed


def test_auto_travel_counts_in_the_machine_clash_check(office, make_booking, make_machine, make_operator, place, simrol, mhow):
    machine = make_machine("Tractor 1", base=simrol)
    first_operator, second_operator = make_operator("Operator 1"), make_operator("Operator 2")
    place(simrol, machine, first_operator, at(6), at(8))
    booking = make_booking(mhow)
    # The machine is free at 08:30, but it must leave Simrol for Mhow first, so it is busy from about 07:45.
    response = office.post(reverse("bookings:assign", args=[booking.pk]), assign_data(machine, second_operator, at(8, 30), at(9, 30), ""))
    assert response.status_code == 200
    # The new job's travel runs into the earlier job, so the message says the machine can't leave in time.
    assert "would have to leave" in response.content.decode()
    assert not booking.assignments.exists()


def test_typed_zero_allows_the_same_slot(office, make_booking, make_machine, make_operator, place, simrol, mhow):
    machine = make_machine("Tractor 1", base=simrol)
    first_operator, second_operator = make_operator("Operator 1"), make_operator("Operator 2")
    place(simrol, machine, first_operator, at(6), at(8))
    booking = make_booking(mhow)
    response = office.post(reverse("bookings:assign", args=[booking.pk]), assign_data(machine, second_operator, at(8, 30), at(9, 30), "0"))
    assert response.status_code == 302
    assert booking.assignments.get().travel_minutes == 0


def test_typed_travel_counts_in_the_machine_clash_check(office, make_booking, make_machine, make_operator, place, simrol, mhow):
    machine = make_machine("Tractor 1")
    place(simrol, machine, make_operator("Operator 1"), at(6), at(8))
    booking = make_booking(mhow)
    # Typed 45 minutes means the machine leaves at 07:45, inside the 06:00 to 08:00 job.
    response = office.post(reverse("bookings:assign", args=[booking.pk]), assign_data(machine, make_operator("Operator 2"), at(8, 30), at(9, 30), "45"))
    assert response.status_code == 200
    assert "would have to leave" in response.content.decode()
    assert not booking.assignments.exists()


def test_an_existing_jobs_travel_counts_in_the_clash_check(office, make_booking, make_machine, make_operator, place, simrol, mhow):
    machine = make_machine("Tractor 1")
    place(mhow, machine, make_operator("Operator 1"), at(10), at(12), travel=30)  # travelling from 09:30
    booking = make_booking(simrol)
    response = office.post(reverse("bookings:assign", args=[booking.pk]), assign_data(machine, make_operator("Operator 2"), at(8), at(9, 45), "0"))
    assert response.status_code == 200
    assert "is still travelling to" in response.content.decode()
    assert not booking.assignments.exists()


def test_back_to_back_with_travel_is_accepted(office, make_booking, make_machine, make_operator, place, simrol, mhow):
    machine = make_machine("Tractor 1")
    place(mhow, machine, make_operator("Operator 1"), at(10), at(12), travel=30)
    booking = make_booking(simrol)
    # Ends at 09:30, exactly when the other machine trip starts.
    response = office.post(reverse("bookings:assign", args=[booking.pk]), assign_data(machine, make_operator("Operator 2"), at(8), at(9, 30), "0"))
    assert response.status_code == 302
    assert booking.assignments.get().slot.upper == at(9, 30)


def test_propose_and_assign_agree_on_a_travel_only_clash(office, make_booking, make_machine, make_operator, place, simrol, mhow):
    machine = make_machine("Tractor 1", base=simrol)
    place(simrol, machine, make_operator("Operator 1"), at(6), at(7))
    make_operator("Operator 2")
    proposal = propose(make_booking(mhow, days=(DAY, DAY)), now=NOW)
    assert proposal.start > at(7)  # the travel from Simrol pushes the start past the job
    # Just before the proposed start the machine is still on the road, so assign must refuse it.
    too_early = make_booking(mhow, days=(DAY, DAY))
    earlier = proposal.start - timedelta(minutes=15)
    refused = office.post(reverse("bookings:assign", args=[too_early.pk]), assign_data(machine, proposal.operator, earlier, earlier + timedelta(hours=1), ""))
    assert refused.status_code == 200 and not too_early.assignments.exists()
    # The proposal itself, POSTed through assign with its own travel, is accepted.
    accepted = office.post(reverse("bookings:assign", args=[proposal.booking.pk]), assign_data(
        proposal.machine, proposal.operator, proposal.start, proposal.end, proposal.travel_minutes,
    ))
    assert accepted.status_code == 302


def test_group_run_refuses_a_travel_clash_all_or_nothing(group, make_booking, make_machine, make_operator, place, simrol, mhow):
    machine = make_machine("Tractor 1")
    # The earlier job ends at 05:40, so the machine can't leave for a 06:00 start with 30 minutes' travel (05:30).
    place(simrol, machine, make_operator("Operator 1"), at(4), at(5, 40))
    add_members(group, make_booking, simrol, mhow)
    with pytest.raises(ValidationError, match="would have to leave"):
        assign_group(group, machine=machine, operator=make_operator("Operator 2"), start=at(6), travel_minutes=30)
    assert not Assignment.objects.filter(booking__group=group).exists()


def test_detail_shows_travel_for_a_prefilled_slot(office, make_booking, make_machine, simrol, mhow):
    booking = make_booking(mhow)
    machine = make_machine("Tractor 1", base=simrol)
    url = reverse("bookings:detail", args=[booking.pk])
    html = office.get(url, {"machine": machine.pk, "start": at(8, 30).isoformat(), "end": at(9, 30).isoformat()}).content.decode()
    assert f"Travel: {travel_minutes(simrol, mhow)} min (" in html
    assert "Suggest best slot" in html


# --- assign_group ----------------------------------------------------------------------------


@pytest.fixture
def group(simrol, tractor):
    sarpanch = Farmer.objects.create(name="Sarpanch", phone="9300000001", village=simrol, is_sarpanch=True)
    return BookingGroup.objects.create(sarpanch=sarpanch, village=simrol, machine_type=tractor)


def add_members(group, make_booking, *villages):
    for village in villages:
        booking = make_booking(village)
        booking.group = group
        booking.save(update_fields=["group"])


def test_group_blank_travel_follows_distances(group, make_booking, make_machine, make_operator, simrol, mhow):
    add_members(group, make_booking, simrol, mhow)
    machine = make_machine("Tractor 1", base=simrol)
    operator = make_operator("Operator 1")
    first, second = assign_group(group, machine=machine, operator=operator, start=at(6), travel_minutes=None)
    leg = travel_minutes(mhow, simrol)
    assert first.booking.village == mhow  # members are ordered by village name
    assert first.travel_minutes == travel_minutes(simrol, mhow)  # the first job travels from the base village
    assert second.travel_minutes == leg
    assert second.slot.lower == first.slot.upper + timedelta(minutes=leg)


def test_group_typed_travel_keeps_the_same_gap(group, make_booking, make_machine, make_operator, simrol, mhow):
    add_members(group, make_booking, simrol, mhow)
    machine = make_machine("Tractor 1", base=simrol)
    operator = make_operator("Operator 1")
    first, second = assign_group(group, machine=machine, operator=operator, start=at(6), travel_minutes=15)
    assert (first.travel_minutes, second.travel_minutes) == (15, 15)
    assert second.slot.lower == first.slot.upper + timedelta(minutes=15)


# --- propose ---------------------------------------------------------------------------------


def test_propose_picks_the_earliest_free_slot(make_booking, make_machine, make_operator, simrol):
    booking = make_booking(simrol)
    machine = make_machine("Tractor 1")
    operator = make_operator("Operator 1")
    proposal = propose(booking, now=NOW)
    assert (proposal.machine, proposal.operator, proposal.start) == (machine, operator, at(6))
    assert proposal.end == at(7)
    assert proposal.travel_minutes == 0 and proposal.origin is None
    assert proposal.reason.startswith("Earliest free slot: Tractor 1 with Operator 1, 6:00 AM on 1 Jul")


def test_propose_skips_a_broken_machine(make_booking, make_machine, make_operator, simrol):
    make_machine("Tractor 1", status=Machine.Status.BROKEN)
    working = make_machine("Tractor 2")
    make_operator("Operator 1")
    proposal = propose(make_booking(simrol), now=NOW)
    assert proposal.machine == working


def test_propose_avoids_an_operator_already_booked(make_booking, make_machine, make_operator, place, simrol):
    busy_machine = make_machine("Tractor 1")
    free_machine = make_machine("Tractor 2")
    busy_operator = make_operator("Operator 1")
    free_operator = make_operator("Operator 2")
    place(simrol, busy_machine, busy_operator, at(6), at(9))
    proposal = propose(make_booking(simrol), now=NOW)
    assert (proposal.machine, proposal.operator, proposal.start) == (free_machine, free_operator, at(6))


def test_propose_waits_for_the_only_operator_to_be_free(make_booking, make_machine, make_operator, place, simrol):
    other_machine = make_machine("Tractor 1")
    make_machine("Tractor 2")
    only_operator = make_operator("Operator 1")
    place(simrol, other_machine, only_operator, at(6), at(9))
    proposal = propose(make_booking(simrol), now=NOW)
    assert proposal.operator == only_operator
    assert proposal.start == at(9)


def test_propose_accounts_for_travel_before_the_slot(make_booking, make_machine, make_operator, place, simrol, mhow):
    machine = make_machine("Tractor 1", base=simrol)
    operator = make_operator("Operator 1")
    place(simrol, machine, operator, at(6), at(7))
    proposal = propose(make_booking(mhow), now=NOW)
    leg = travel_minutes(simrol, mhow)
    assert proposal.travel_minutes == leg
    # The machine can't leave until the earlier job is done, so the first start that works is 07:00 plus the leg.
    assert proposal.start >= at(7) + timedelta(minutes=leg)
    assert proposal.start < at(7) + timedelta(minutes=leg + 15)


def test_propose_stays_inside_working_hours_and_moves_to_the_next_day(make_booking, make_machine, make_operator, place, simrol):
    machine = make_machine("Tractor 1")
    operator = make_operator("Operator 1")
    place(simrol, machine, operator, at(6), at(19, 30))  # 19:30 to 20:00 is too short for a one-hour job
    next_day = DAY + timedelta(days=1)
    proposal = propose(make_booking(simrol, days=(DAY, next_day)), now=NOW)
    assert proposal.start == at(6, day=next_day)


def test_propose_returns_none_past_preferred_to(make_booking, make_machine, make_operator, place, simrol):
    machine = make_machine("Tractor 1")
    operator = make_operator("Operator 1")
    place(simrol, machine, operator, at(6), at(20))
    booking = make_booking(simrol, days=(DAY, DAY))
    assert propose(booking, now=NOW) is None
    assert no_proposal_message(booking) == "No free machine and operator before 2 Jul."


def test_propose_tie_break_prefers_less_travel(make_booking, make_machine, make_operator, simrol, mhow):
    far_machine = make_machine("Tractor A", base=simrol)
    near_machine = make_machine("Tractor B", base=mhow)
    operator = make_operator("Operator 1")
    proposal = propose(make_booking(mhow), now=NOW)
    # Both start at 06:00, but Tractor B is already at Mhow. The name order would pick Tractor A.
    assert (proposal.machine, proposal.start, proposal.travel_minutes) == (near_machine, at(6), 0)
    assert far_machine != proposal.machine and operator == proposal.operator


def test_propose_query_count_stays_small(django_assert_max_num_queries, make_booking, make_machine, make_operator, place, simrol, mhow):
    machines = [make_machine(f"Tractor {n}", base=simrol if n % 2 else mhow) for n in range(1, 6)]
    operators = [make_operator(f"Operator {n}") for n in range(1, 4)]
    for index, machine in enumerate(machines):
        for day_offset in range(2):
            start = at(6 + 2 * day_offset, day=DAY + timedelta(days=index % 2))
            place(simrol, machine, operators[index % 3], start, start + timedelta(hours=2))
    booking = make_booking(mhow, days=(DAY, DAY + timedelta(days=3)))
    with django_assert_max_num_queries(15):
        assert propose(booking, now=NOW) is not None


# --- next_in_queue ---------------------------------------------------------------------------


def test_next_in_queue_returns_the_oldest_open_booking(make_booking, make_machine, make_operator, simrol, mhow):
    make_machine("Tractor 1")
    make_operator("Operator 1")
    oldest = make_booking(simrol)
    make_booking(mhow)
    booking, proposal, skipped = next_in_queue(now=NOW)
    assert booking == oldest
    assert proposal is not None and proposal.start == at(6)
    assert skipped == []


def test_next_in_queue_skips_rain_waiting_bookings_and_lists_them(make_booking, make_machine, make_operator, machine_type, simrol, mhow):
    make_machine("Tractor 1")
    make_operator("Operator 1")
    rain_wait = make_booking(simrol, machine_type=machine_type)  # seed drill: waits for 100 mm of rain
    ready = make_booking(mhow)
    booking, proposal, skipped = next_in_queue(now=NOW)
    assert booking == ready and proposal is not None
    assert [skipped_booking for skipped_booking, _ in skipped] == [rain_wait]
    assert "mm" in skipped[0][1]


def test_next_in_queue_skips_assigned_bookings(make_booking, make_machine, make_operator, place, simrol, mhow):
    machine = make_machine("Tractor 1")
    operator = make_operator("Operator 1")
    assigned = make_booking(simrol)
    Assignment.objects.create(booking=assigned, machine=machine, operator=operator, slot=DateTimeTZRange(at(15), at(16)))
    waiting = make_booking(mhow)
    booking, _, _ = next_in_queue(now=NOW)
    assert booking == waiting


# --- views -----------------------------------------------------------------------------------


@pytest.fixture
def plain_user(django_user_model, db):
    client = Client()
    client.force_login(django_user_model.objects.create_user(username="plain"))
    return client


def test_schedule_next_page_is_staff_only(office, plain_user, make_booking, simrol):
    make_booking(simrol, days=(SOON, SOON))
    url = reverse("bookings:schedule-next")
    assert office.get(url).status_code == 200
    assert plain_user.get(url).status_code == 403
    assert Client().get(url).status_code == 302


def test_use_this_slot_prefills_and_posts(office, make_booking, make_machine, make_operator, simrol, mhow):
    machine = make_machine("Tractor 1", base=simrol)
    operator = make_operator("Operator 1")
    booking = make_booking(mhow, days=(SOON, SOON))
    page = office.get(reverse("bookings:schedule-next"))
    proposal = page.context["proposal"]
    assert proposal.booking == booking
    assert f"machine={machine.pk}" in page.context["use_url"]
    prefilled = office.get(page.context["use_url"])
    assert prefilled.status_code == 200
    assert prefilled.context["form"].initial["machine"] == machine.pk
    response = office.post(
        reverse("bookings:assign", args=[booking.pk]),
        assign_data(proposal.machine, proposal.operator, timezone.localtime(proposal.start), timezone.localtime(proposal.end), proposal.travel_minutes),
    )
    assert response.status_code == 302
    assert booking.assignments.get().slot.lower == proposal.start


def test_suggest_best_slot_redirects_to_the_prefilled_form(office, make_booking, make_machine, make_operator, simrol):
    machine = make_machine("Tractor 1")
    make_operator("Operator 1")
    booking = make_booking(simrol, days=(SOON, SOON))
    response = office.get(reverse("bookings:suggest", args=[booking.pk]))
    assert response.status_code == 302
    assert f"machine={machine.pk}" in response.url
    page = office.get(response.url)
    assert page.status_code == 200
    assert "Assign machine and operator" in page.content.decode()


def test_suggest_best_slot_shows_the_reason_when_nothing_fits(office, make_booking, make_machine, make_operator, place, simrol):
    machine = make_machine("Tractor 1")
    operator = make_operator("Operator 1")
    place(simrol, machine, operator, at(6, day=SOON), at(20, day=SOON))
    booking = make_booking(simrol, days=(SOON, SOON))
    response = office.get(reverse("bookings:suggest", args=[booking.pk]), follow=True)
    assert no_proposal_message(booking) in response.content.decode()
    assert response.redirect_chain[-1][0] == reverse("bookings:detail", args=[booking.pk])
