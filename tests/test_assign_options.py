from datetime import timedelta
from decimal import Decimal
from unittest import mock

import httpx
import pytest
from django.urls import reverse

from bookings.assign_options import assign_options
from bookings.forms import ready_machines
from bookings.groups import slot_length
from bookings.models import VillageTravel
from bookings.travel import road_travel, travel_minutes
from core.models import Operator
from test_scheduler import (  # noqa: F401
    at, indore, make_booking, make_machine, make_operator, make_village, mhow, place, simrol, tractor,
)
from test_staff_pages import office  # noqa: F401


@pytest.fixture
def kampel(indore):
    return make_village(indore, "Kampel", "22.5500", "75.9300")  # about 3.5 km from Simrol


def options(booking, start, end, selected=None):
    machines = ready_machines(booking.machine_type)
    operators = Operator.objects.filter(is_active=True, can_operate=booking.machine_type)
    return assign_options(booking, start, end, machines, operators, selected)


def names(found):
    return [option.item.name for option in found]


def osrm_reply(*rows):
    """An OSRM table response: one (seconds, metres) row per source, to one destination."""
    data = {"code": "Ok", "durations": [[s] for s, _ in rows], "distances": [[m] for _, m in rows]}
    return httpx.Response(200, json=data, request=httpx.Request("GET", "https://osrm.test"))


def test_busy_machines_and_operators_are_left_out(make_booking, make_machine, make_operator, place, simrol, mhow):
    booked, on_the_road, free = (make_machine(name, base=simrol) for name in ("Booked", "On the road", "Free"))
    busy_operator, other_operator, free_operator = (make_operator(name) for name in ("Busy", "Other", "Idle"))
    place(simrol, booked, busy_operator, at(9), at(11))
    # Ends at 13:50 in Mhow, so it can't make the 45-minute trip to Simrol for 14:00.
    place(mhow, on_the_road, other_operator, at(12), at(13, 50))
    machines, operators = options(make_booking(simrol), at(10), at(15))
    assert names(machines) == ["Free"]
    machines, operators = options(make_booking(simrol), at(14), at(15))
    assert names(machines) == ["Booked", "Free"]
    assert set(names(operators)) == {"Busy", "Other", "Idle"}
    _, operators = options(make_booking(simrol), at(10), at(11))
    assert set(names(operators)) == {"Other", "Idle"}


def test_machines_nearest_first_using_the_same_day_location(make_booking, make_machine, make_operator, place, simrol, mhow, kampel):
    from_mhow = make_machine("A from Mhow", base=mhow)
    worked_kampel = make_machine("B worked in Kampel", base=mhow)
    worked_yesterday = make_machine("C worked yesterday", base=mhow)
    make_machine("D at home", base=simrol)
    make_machine("E no garage")
    operator = make_operator("Operator 1")
    place(kampel, worked_kampel, operator, at(8), at(10))
    place(simrol, worked_yesterday, operator, at(8) - timedelta(days=1), at(10) - timedelta(days=1))
    machines, _ = options(make_booking(simrol), at(14), at(15))
    mhow_minutes = travel_minutes(mhow, simrol)
    kampel_minutes = travel_minutes(kampel, simrol)
    assert 0 < kampel_minutes < mhow_minutes
    assert names(machines) == ["D at home", "B worked in Kampel", "A from Mhow", "C worked yesterday", "E no garage"]
    labels = [option.label for option in machines]
    assert labels[0] == "D at home · 0 min · at garage (Simrol)"
    assert labels[1] == f"B worked in Kampel · {kampel_minutes} min · at Kampel (free from 10:00 AM)"
    assert labels[2] == f"A from Mhow · {mhow_minutes} min · at garage (Mhow)"
    assert labels[4] == "E no garage · travel unknown · no garage set"
    assert from_mhow.pk == machines[2].item.pk


def test_operator_order_crew_then_nearest_then_garage_then_fewest_hours(make_booking, make_machine, make_operator, place, simrol, mhow, kampel):
    machine = make_machine("Tractor 1", base=kampel)
    other_machine = make_machine("Tractor 2", base=mhow)
    third_machine = make_machine("Tractor 3", base=mhow)
    crew, near_busy, near_light, far, idle = (
        make_operator(name) for name in ("Crew", "Near busy", "Near light", "Far", "Idle")
    )
    place(simrol, machine, crew, at(10), at(12))  # the machine and its crew are in Simrol from 12:00
    place(simrol, other_machine, near_busy, at(9), at(12))  # 3 hours today
    place(simrol, third_machine, near_light, at(11), at(12))  # 1 hour today
    place(mhow, other_machine, far, at(6), at(8))
    _, operators = options(make_booking(simrol), at(14), at(15), selected=machine.pk)
    # Idle has no job today, so counts as at Tractor 1's garage in Kampel: nearer than Mhow, further than Simrol.
    assert names(operators) == ["Crew", "Near light", "Near busy", "Idle", "Far"]
    labels = [option.label for option in operators]
    assert labels[0] == "Crew · on this machine already · 2 h booked today"
    assert labels[1] == "Near light · 0 min away · 1 h booked today"
    assert labels[3] == "Idle · no earlier job today"
    assert labels[4] == f"Far · {travel_minutes(mhow, simrol)} min away · 2 h booked today"


def test_osrm_road_time_is_cached_and_a_second_load_makes_no_request(settings, office, make_booking, make_machine, make_operator, simrol, mhow, kampel):
    settings.OSRM_URL = "https://osrm.test"
    booking = make_booking(simrol)
    make_machine("Tractor 1", base=mhow)
    make_machine("Tractor 2", base=kampel)
    make_operator("Operator 1")
    url = reverse("bookings:assign-options", args=[booking.pk])
    params = {"start": at(8).strftime("%Y-%m-%dT%H:%M")}
    with mock.patch("bookings.travel.httpx.get", return_value=osrm_reply((1500, 21345), (240, 3900))) as get:
        first = office.get(url, params).content.decode()
        second = office.get(url, params).content.decode()
    assert get.call_count == 1
    requested = get.call_args.args[0]
    assert requested.startswith("https://osrm.test/table/v1/driving/75.756500,22.552400;75.930000,22.550000;75.923700,22.518900?")
    assert "sources=0;1&destinations=2&annotations=duration,distance" in requested
    assert get.call_args.kwargs["headers"] == {"User-Agent": "KhetSaathi/1.0"}
    assert first == second
    assert "Tractor 2 · 5 min · at garage (Kampel)" in first  # 4 minutes by road, rounded up to 5
    assert "Tractor 1 · 25 min · at garage (Mhow)" in first
    assert 'name="travel_minutes" value="5"' in first  # filled in for the preselected nearest machine
    assert VillageTravel.objects.get(from_village=mhow, to_village=simrol).km == Decimal("21.35")


@pytest.mark.parametrize("failure", [httpx.ConnectTimeout("slow"), {"code": "NoRoute"}])
def test_osrm_failure_falls_back_to_straight_line(settings, simrol, mhow, failure):
    settings.OSRM_URL = "https://osrm.test"
    if isinstance(failure, Exception):
        patch = mock.patch("bookings.travel.httpx.get", side_effect=failure)
    else:
        reply = httpx.Response(200, json=failure, request=httpx.Request("GET", "https://osrm.test"))
        patch = mock.patch("bookings.travel.httpx.get", return_value=reply)
    with patch as get:
        found = road_travel([mhow], simrol)
    assert get.call_count == 1
    assert found[mhow.pk][0] == travel_minutes(mhow, simrol)
    assert not VillageTravel.objects.exists()


def test_osrm_off_makes_no_request(simrol, mhow):
    with mock.patch("bookings.travel.httpx.get") as get:
        assert road_travel([mhow, simrol], simrol)[simrol.pk] == (0, Decimal("0.00"))
    get.assert_not_called()


def test_saved_travel_matches_the_road_time_in_the_list(settings, office, make_booking, make_machine, make_operator, simrol, mhow):
    settings.OSRM_URL = "https://osrm.test"
    booking = make_booking(simrol, acres="2.10")
    machine = make_machine("Tractor 1", base=mhow)
    operator = make_operator("Operator 1")
    with mock.patch("bookings.travel.httpx.get", return_value=osrm_reply((1500, 21345))) as get:
        office.get(reverse("bookings:assign-options", args=[booking.pk]), {"start": at(8).strftime("%Y-%m-%dT%H:%M")})
        response = office.post(reverse("bookings:assign", args=[booking.pk]), {
            "machine": machine.pk, "operator": operator.pk, "start": at(8).strftime("%Y-%m-%dT%H:%M"),
            "end": "", "travel_minutes": "",
        })
    assert response.status_code == 302
    assert get.call_count == 1
    assignment = booking.assignments.get()
    assert assignment.travel_minutes == 25
    assert assignment.slot.upper == at(8) + slot_length(booking)  # blank end: 2.10 acres -> 2 h 15 min


def test_fragment_lists_free_choices_and_preselects_the_best(office, make_booking, make_machine, make_operator, place, simrol, mhow):
    booking = make_booking(simrol)
    near = make_machine("Near", base=simrol)
    make_machine("Far", base=mhow)
    busy = make_machine("Busy", base=simrol)
    operator = make_operator("Operator 1")
    place(simrol, busy, make_operator("Operator 2"), at(7), at(10))
    response = office.get(reverse("bookings:assign-options", args=[booking.pk]), {"start": at(8).strftime("%Y-%m-%dT%H:%M")})
    assert response.status_code == 200
    html = response.content.decode()
    assert 'id="id_machine_field"' in html and 'id="id_operator_field"' in html
    assert "Busy" not in html and "Operator 2" not in html
    assert html.index("Near ·") < html.index("Far ·")
    assert f'<option value="{near.pk}" selected>' in html
    assert f'<option value="{operator.pk}" selected>' in html


def test_fragment_without_a_start_lists_every_ready_machine(office, make_booking, make_machine, make_operator, place, simrol):
    booking = make_booking(simrol)
    busy = make_machine("Busy", base=simrol)
    place(simrol, busy, make_operator("Operator 1"), at(7), at(10))
    html = office.get(reverse("bookings:assign-options", args=[booking.pk])).content.decode()
    assert "Busy" in html and "Pick the start time first" in html


def test_detail_puts_the_slot_before_machine_and_operator(office, make_booking, make_machine, simrol):
    booking = make_booking(simrol)
    make_machine("Tractor 1", base=simrol)
    html = office.get(reverse("bookings:detail", args=[booking.pk])).content.decode()
    assert html.index('id="id_start"') < html.index('id="id_end"') < html.index('id="id_machine"') < html.index('id="id_operator"')
    assert reverse("bookings:assign-options", args=[booking.pk]) in html
