from datetime import timedelta
from decimal import Decimal

import pytest
from django.db.backends.postgresql.psycopg_any import DateTimeTZRange
from django.urls import reverse
from django.utils import timezone

from bookings import replan as replan_module
from bookings.models import Assignment, Booking
from bookings.replan import ReplanChoice, affected_bookings, apply_replan, choices_from_rows, preview_replan
from core.models import Farmer, Machine, MachineType, Operator
from operations.services import report_breakdown
from test_staff_pages import office  # noqa: F401


def tomorrow_at(hour):
    day = timezone.localdate() + timedelta(days=1)
    return timezone.make_aware(timezone.datetime(day.year, day.month, day.day, hour))


@pytest.fixture
def tractor(db):
    return MachineType.objects.create(
        name="Tractor", code="tractor", billing_unit=MachineType.BillingUnit.HOUR, rate=Decimal("900.00"),
    )


@pytest.fixture
def broken(tractor):
    return Machine.objects.create(name="Tractor A", machine_type=tractor)


@pytest.fixture
def spare(tractor):
    return Machine.objects.create(name="Tractor B", machine_type=tractor)


@pytest.fixture
def driver(tractor):
    operator = Operator.objects.create(name="Driver", phone="9000000500", hourly_pay=Decimal("200.00"))
    operator.can_operate.add(tractor)
    return operator


def schedule(farmer, tractor, machine, operator, start_hour, hours=1, created_offset=0):
    booking = Booking.objects.create(
        farmer=farmer, machine_type=tractor, village=farmer.village, area_value=Decimal("1.00"),
        area_unit=Booking.AreaUnit.ACRE, preferred_from=timezone.localdate() + timedelta(days=1),
        preferred_to=timezone.localdate() + timedelta(days=3), status=Booking.Status.SCHEDULED,
    )
    Booking.objects.filter(pk=booking.pk).update(created_at=timezone.now() - timedelta(hours=10 - created_offset))
    start = tomorrow_at(start_hour)
    assignment = Assignment.objects.create(
        booking=booking, machine=machine, operator=operator, slot=DateTimeTZRange(start, start + timedelta(hours=hours)),
    )
    return booking, assignment


@pytest.fixture
def two_bookings(farmer, village, tractor, broken, driver):
    other = Farmer.objects.create(name="Sita Devi", phone="9000000002", village=village)
    first, first_a = schedule(farmer, tractor, broken, driver, 8, created_offset=0)
    second, second_a = schedule(other, tractor, broken, driver, 10, created_offset=1)
    return first, second, first_a, second_a


def test_affected_bookings_are_scheduled_future_ones_in_queue_order(two_bookings, broken, tractor, driver, farmer):
    first, second, *_ = two_bookings
    done, _ = schedule(farmer, tractor, broken, driver, 14)
    Booking.objects.filter(pk=done.pk).update(status=Booking.Status.COMPLETED)
    past, past_a = schedule(farmer, tractor, broken, driver, 16)
    Assignment.objects.filter(pk=past_a.pk).update(slot=DateTimeTZRange(timezone.now() - timedelta(days=2), timezone.now() - timedelta(days=2) + timedelta(hours=1)))
    assert affected_bookings(broken) == [first, second]


def test_preview_proposes_other_machines_in_sequence_and_writes_nothing(two_bookings, broken, spare, driver):
    first, second, first_a, second_a = two_bookings
    broken.status = Machine.Status.BROKEN
    broken.save()
    rows = preview_replan(broken)
    assert [row.booking for row in rows] == [first, second]
    proposals = [row.proposal for row in rows]
    assert all(p.machine == spare for p in proposals)
    # One operator, so the second proposal comes after the first: they never overlap.
    assert proposals[0].end <= proposals[1].start
    # Nothing was written: the old assignments are still the only ones and still active.
    assert list(Assignment.objects.filter(is_active=True).order_by("pk")) == [first_a, second_a]
    assert Assignment.objects.count() == 2
    assert Booking.objects.get(pk=first.pk).status == Booking.Status.SCHEDULED


def test_preview_never_offers_the_broken_machine_even_if_it_looks_ready(two_bookings, broken, spare):
    rows = preview_replan(broken)  # status is still AVAILABLE here
    assert all(row.proposal.machine != broken for row in rows)


def test_apply_moves_bookings_keeps_history_and_notifies_after_commit(
    two_bookings, broken, spare, office, django_capture_on_commit_callbacks, monkeypatch, django_user_model,
):
    first, second, first_a, second_a = two_bookings
    sent = []
    monkeypatch.setattr(replan_module, "notify", lambda **kwargs: sent.append(kwargs))
    staff = django_user_model.objects.get(username="office")
    choices = choices_from_rows(preview_replan(broken))
    with django_capture_on_commit_callbacks(execute=False) as callbacks:
        results = apply_replan(broken, staff, choices)
    assert sent == []  # nothing goes out until the commit
    assert [r.outcome for r in results] == ["moved", "moved"]
    for callback in callbacks:
        callback()
    assert len(sent) == 2 and {s["farmer"] for s in sent} == {first.farmer, second.farmer}
    assert all(s["template_key"].startswith("booking_changed:") for s in sent)
    first_a.refresh_from_db()
    assert first_a.is_active is False  # kept, not deleted
    new = first.assignments.get(is_active=True)
    assert new.machine == spare and first.assignments.count() == 2
    assert Booking.objects.get(pk=first.pk).status == Booking.Status.SCHEDULED


def test_booking_with_no_free_slot_goes_back_to_the_queue(two_bookings, broken, django_capture_on_commit_callbacks, monkeypatch, django_user_model, office):
    first, second, first_a, _ = two_bookings
    sent = []
    monkeypatch.setattr(replan_module, "notify", lambda **kwargs: sent.append(kwargs))
    rows = preview_replan(broken)  # no other machine exists
    assert [row.proposal for row in rows] == [None, None]
    with django_capture_on_commit_callbacks(execute=True):
        results = apply_replan(broken, django_user_model.objects.get(username="office"), choices_from_rows(rows))
    assert [r.outcome for r in results] == ["queued", "queued"]
    first.refresh_from_db()
    assert first.status == Booking.Status.QUEUED and "Moved back to the queue after Tractor A" in first.notes
    first_a.refresh_from_db()
    assert first_a.is_active is False
    assert len(sent) == 2 and sent[0]["template_key"].startswith("booking_requeued:")


def test_a_clash_on_one_booking_is_reported_and_the_rest_still_move(two_bookings, broken, spare, driver, django_user_model, office):
    first, second, first_a, _ = two_bookings
    rows = preview_replan(broken)
    choices = choices_from_rows(rows)
    # Someone books the spare machine at the first proposal's time before staff confirm.
    blocker = Booking.objects.create(
        farmer=first.farmer, machine_type=first.machine_type, village=first.village, area_value=Decimal("1"),
        area_unit="ACRE", preferred_from=timezone.localdate(), preferred_to=timezone.localdate(), status="SCHEDULED",
    )
    other_operator = Operator.objects.create(name="Other", phone="9000000501", hourly_pay=Decimal("1"))
    Assignment.objects.create(
        booking=blocker, machine=spare, operator=other_operator, slot=DateTimeTZRange(choices[0].start, choices[0].end),
    )
    results = apply_replan(broken, django_user_model.objects.get(username="office"), choices)
    assert [r.outcome for r in results] == ["failed", "moved"]
    assert "already booked" in results[0].detail
    first_a.refresh_from_db()
    assert first_a.is_active is True  # the failed booking keeps its old assignment
    assert Booking.objects.get(pk=first.pk).status == Booking.Status.SCHEDULED


def test_a_database_integrity_error_is_reported_not_raised(two_bookings, broken, spare, driver, monkeypatch, django_user_model, office):
    first, _, first_a, _ = two_bookings
    choices = choices_from_rows(preview_replan(broken))[:1]
    blocker = Booking.objects.create(
        farmer=first.farmer, machine_type=first.machine_type, village=first.village, area_value=Decimal("1"),
        area_unit="ACRE", preferred_from=timezone.localdate(), preferred_to=timezone.localdate(), status="SCHEDULED",
    )
    Assignment.objects.create(
        booking=blocker, machine=spare, operator=Operator.objects.create(name="X", phone="9000000502", hourly_pay=Decimal("1")),
        slot=DateTimeTZRange(choices[0].start, choices[0].end),
    )
    monkeypatch.setattr(replan_module, "machine_busy_clash", lambda *a, **k: None)  # the check misses it; the database doesn't
    results = apply_replan(broken, django_user_model.objects.get(username="office"), choices)
    assert results[0].outcome == "failed" and "Someone else took" in results[0].detail
    first_a.refresh_from_db()
    assert first_a.is_active is True


def test_rows_already_changed_are_skipped(two_bookings, broken, spare, django_user_model, office):
    first, *_ = two_bookings
    choices = choices_from_rows(preview_replan(broken))
    results = apply_replan(broken, django_user_model.objects.get(username="office"), choices)
    again = apply_replan(broken, django_user_model.objects.get(username="office"), choices)
    assert [r.outcome for r in results] == ["moved", "moved"]
    assert [r.outcome for r in again] == ["skipped", "skipped"]


# Views

def break_machine(machine):
    report_breakdown(machine, "Engine seized")


def test_machine_page_offers_replan_only_when_broken_with_affected_bookings(office, two_bookings, broken, spare):
    page = reverse("core:machine-detail", args=[broken.pk])
    assert "Re-plan affected bookings" not in office.get(page).content.decode()
    break_machine(broken)
    assert "Re-plan affected bookings (2)" in office.get(page).content.decode()
    assert "Re-plan affected bookings" not in office.get(reverse("core:machine-detail", args=[spare.pk])).content.decode()


def test_preview_page_lists_old_and_proposed_slots_with_checkboxes(office, two_bookings, broken, spare):
    break_machine(broken)
    response = office.get(reverse("bookings:machine-replan", args=[broken.pk]))
    html = response.content.decode()
    assert response.status_code == 200
    assert html.count('name="apply"') == 2 and "Tractor B" in html and "Meera Patel" in html
    assert Assignment.objects.filter(is_active=True, machine=spare).count() == 0


def test_preview_page_says_when_there_is_no_free_slot(office, two_bookings, broken):
    break_machine(broken)
    assert "No free slot, back to queue" in office.get(reverse("bookings:machine-replan", args=[broken.pk])).content.decode()


def test_confirm_applies_only_the_ticked_rows_and_shows_a_summary(office, two_bookings, broken, spare):
    first, second, first_a, second_a = two_bookings
    break_machine(broken)
    url = reverse("bookings:machine-replan", args=[broken.pk])
    rows = preview_replan(broken)
    data = {"apply": [str(first.pk)]}
    for row in rows[:1]:
        p, b = row.proposal, row.booking.pk
        data.update({f"machine_{b}": p.machine.pk, f"operator_{b}": p.operator.pk, f"start_{b}": p.start.isoformat(),
                     f"end_{b}": p.end.isoformat(), f"travel_{b}": p.travel_minutes})
    response = office.post(url, data)
    html = response.content.decode()
    assert response.status_code == 200 and "1 moved" in html
    first_a.refresh_from_db(), second_a.refresh_from_db()
    assert first_a.is_active is False and second_a.is_active is True
    assert first.assignments.filter(is_active=True, machine=spare).count() == 1


def test_confirm_with_nothing_ticked_goes_back_with_an_error(office, two_bookings, broken):
    break_machine(broken)
    response = office.post(reverse("bookings:machine-replan", args=[broken.pk]), {}, follow=True)
    assert "Tick at least one booking" in " ".join(str(m) for m in response.context["messages"])


def test_machine_that_is_not_broken_cannot_be_replanned(office, two_bookings, broken):
    response = office.get(reverse("bookings:machine-replan", args=[broken.pk]), follow=True)
    assert "nothing to re-plan" in " ".join(str(m) for m in response.context["messages"])


def test_replan_requires_a_staff_login(client, two_bookings, broken, django_user_model):
    url = reverse("bookings:machine-replan", args=[broken.pk])
    assert client.get(url).status_code == 302
    client.force_login(django_user_model.objects.create_user(username="nobody"))
    assert client.get(url).status_code == 403
    assert client.post(url, {"apply": ["1"]}).status_code == 403
