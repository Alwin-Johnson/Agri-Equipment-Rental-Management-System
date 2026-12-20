from datetime import timedelta
from decimal import Decimal
from io import StringIO

import pytest
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone

from billing.models import Bill, Payment
from bookings.models import Assignment, Booking, MissedCall, RainfallReading
from bookings.rain import rain_totals
from bookings.scheduling import operator_busy_clash
from bookings.travel import distance_km, machine_busy_clash, travel_minutes
from core.models import Farmer, Machine, Operator, Village
from notifications.models import NotificationLog
from operations.models import Job, SparePart, Tool, ToolCheckout, ToolRequest

SCALE = 0.1


@pytest.fixture
def seeded(db, monkeypatch):
    monkeypatch.setenv("DEMO_PASSWORD", "test-demo-password")
    call_command("seed_demo")
    linked = list(Farmer.objects.filter(telegram_chat_id__isnull=False).values_list("pk", "name", "phone", "telegram_chat_id", "village_id"))
    out = StringIO()
    call_command("seed_season", scale=SCALE, stdout=out)
    return out.getvalue(), linked


@pytest.fixture
def office_client(client, django_user_model):
    user = django_user_model.objects.create_user(username="season-tester")
    user.groups.add(Group.objects.get(name="Admin"))
    client.force_login(user)
    return client


def counts():
    return {
        model.__name__: model.objects.count()
        for model in (Booking, Assignment, Job, Bill, Payment, RainfallReading, ToolCheckout, MissedCall, Machine, Operator)
    }


def demo_booking(label):
    return Booking.objects.get(notes__startswith=f"[season] DEMO {label}")


def tomorrow_at(hour, minute=0):
    day = timezone.localdate() + timedelta(days=1)
    from datetime import datetime, time

    return datetime.combine(day, time(hour, minute), tzinfo=timezone.get_default_timezone())


def form_time(moment):
    return timezone.localtime(moment).strftime("%Y-%m-%dT%H:%M")


def tractor_operator_not_in(*busy):
    return Operator.objects.filter(is_active=True, can_operate__code="tractor").exclude(pk__in=[o.pk for o in busy]).first()


def test_season_is_added_once_and_touches_nothing_it_must_not(seeded):
    output, linked_before = seeded
    assert "DEMO CHEAT SHEET" in output and "Season data ready" in output
    for label in ("1", "2", "3", "4", "5", "6", "7", "8", "9", "10", "11", "12"):
        assert f"--- DEMO {label}:" in output

    before = counts()
    second = StringIO()
    call_command("seed_season", scale=SCALE, stdout=second)
    assert "Season data already exists." in second.getvalue()
    assert counts() == before

    assert NotificationLog.objects.count() == 0
    # Telegram-linked farmers are exactly as seed_demo left them, and none of them has season bookings.
    assert list(Farmer.objects.filter(telegram_chat_id__isnull=False).values_list("pk", "name", "phone", "telegram_chat_id", "village_id")) == linked_before
    assert not Booking.objects.filter(notes__startswith="[season]", farmer__telegram_chat_id__isnull=False).exists()

    jobs = Job.objects.filter(assignment__booking__notes__startswith="[season] history")
    assert jobs.exists()
    for machine in Machine.objects.all():
        readings = list(
            Job.objects.filter(assignment__machine=machine, end_hour_meter__isnull=False)
            .order_by("assignment__slot").values_list("start_hour_meter", "end_hour_meter")
        )
        ordered = sorted(readings, key=lambda pair: pair[0])
        assert readings == ordered, machine
        assert all(end >= start for start, end in readings)
        if readings:
            assert machine.engine_hours >= max(end for _, end in readings), machine
    assert Bill.objects.filter(pay_after_mandi=True).exists()


def test_rain_and_operator_portal_scenarios(seeded):
    barotha = Village.objects.get(name="Barotha")
    totals = rain_totals([v.pk for v in Village.objects.all()])
    assert totals[barotha.pk] < Decimal("100")
    assert Decimal("70") <= totals[barotha.pk] < Decimal("100")
    other = Village.objects.get(name="Sanwer")
    assert totals[other.pk] >= Decimal("100")
    waiting = Booking.objects.filter(village=barotha, machine_type__code="seed-drill", status__in=(Booking.Status.REQUESTED, Booking.Status.QUEUED))
    assert waiting.count() >= 6
    assert len({b.created_at.date() for b in waiting}) >= 6

    operator = Operator.objects.get(user__username="operator")
    today = timezone.localdate()
    mine = Assignment.objects.filter(operator=operator, is_active=True, slot__startswith__date=today)
    scheduled = mine.filter(booking__status=Booking.Status.SCHEDULED)
    started = mine.filter(booking__status=Booking.Status.IN_PROGRESS, booking__machine_type__code="combine")
    assert scheduled.exists()
    job = Job.objects.get(assignment=started.get())
    assert job.started_at and job.start_hour_meter is not None and job.ended_at is None

    assert Machine.objects.filter(name="Tractor 7").exists()
    belt = SparePart.objects.get(name="Combine belt")
    assert belt.stock_qty <= belt.min_qty
    assert ToolCheckout.objects.filter(returned_at__isnull=True, due_back=today - timedelta(days=7)).exists()
    assert ToolRequest.objects.filter(status=ToolRequest.Status.REQUESTED).count() >= 2
    assert MissedCall.objects.filter(status=MissedCall.Status.OPEN).count() >= 3
    assert Tool.objects.filter(status=Tool.Status.CHECKED_OUT).count() >= 2


def test_double_booking_and_travel_scenarios_are_refused_then_accepted(seeded, office_client):
    # DEMO 1: the machine is busy 09:00-13:00 tomorrow.
    busy = demo_booking("1a")
    machine = busy.assignments.get().machine
    second = demo_booking("1b")
    operator = tractor_operator_not_in(busy.assignments.get().operator)
    clash = machine_busy_clash(machine, tomorrow_at(10), tomorrow_at(12), 0)
    assert clash is not None and clash.kind == "slot"
    response = office_client.post(reverse("bookings:assign", args=[second.pk]), {
        "machine": machine.pk, "operator": operator.pk, "start": form_time(tomorrow_at(10)), "end": form_time(tomorrow_at(12)), "travel_minutes": "0",
    })
    assert response.status_code == 200
    assert not second.assignments.exists()
    assert "machine" in response.context["form"].errors

    # DEMO 2: the same machine in a village 10-15 km away. 13:00 is refused, 13:00 plus the travel time works.
    far = demo_booking("2")
    start = tomorrow_at(13)
    refused = office_client.post(reverse("bookings:assign", args=[far.pk]), {
        "machine": machine.pk, "operator": operator.pk, "start": form_time(start), "end": form_time(start + timedelta(hours=2)), "travel_minutes": "",
    })
    assert refused.status_code == 200
    assert not far.assignments.exists()
    assert "machine" in refused.context["form"].errors
    minutes = travel_minutes(busy.village, far.village)
    assert minutes and 10 <= distance_km(busy.village, far.village) <= 15
    later = start + timedelta(minutes=minutes)
    accepted = office_client.post(reverse("bookings:assign", args=[far.pk]), {
        "machine": machine.pk, "operator": operator.pk, "start": form_time(later), "end": form_time(later + timedelta(hours=2)), "travel_minutes": str(minutes),
    })
    assert accepted.status_code == 302, accepted.context["form"].errors if accepted.context else accepted
    assignment = far.assignments.get()
    assert assignment.machine == machine and assignment.travel_minutes == minutes

    # DEMO 3: the operator is busy 09:00-13:00 on another machine.
    busy_operator_job = demo_booking("3a")
    busy_assignment = busy_operator_job.assignments.get()
    target = demo_booking("3b")
    spare = Machine.objects.filter(machine_type__code="tractor", status=Machine.Status.AVAILABLE).exclude(pk__in=[machine.pk, busy_assignment.machine_id]).first()
    assert operator_busy_clash(busy_assignment.operator, tomorrow_at(10), tomorrow_at(12)) is not None
    refused_operator = office_client.post(reverse("bookings:assign", args=[target.pk]), {
        "machine": spare.pk, "operator": busy_assignment.operator_id, "start": form_time(tomorrow_at(10)), "end": form_time(tomorrow_at(12)), "travel_minutes": "0",
    })
    assert refused_operator.status_code == 200
    assert not target.assignments.exists()
    assert "operator" in refused_operator.context["form"].errors
