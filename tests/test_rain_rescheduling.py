from datetime import timedelta
from decimal import Decimal
from unittest import mock

import pytest
from django.db.backends.postgresql.psycopg_any import DateTimeTZRange
from django.utils import timezone

from bookings.models import Assignment, Booking
from bookings.rain import record_reading, reschedule_for_rainfall
from core.models import District, Farmer, Machine, MachineType, Operator, Village
from operations.models import Job


@pytest.fixture
def rain_setup(db):
    district = District.objects.create(name="Indore", bigha_to_acre=Decimal("0.6198"))
    village = Village.objects.create(name="Simrol", district=district, lat=Decimal("22.5189"), lng=Decimal("75.9237"))
    drill_type = MachineType.objects.create(
        name="Seed drill", code="seed-drill", billing_unit=MachineType.BillingUnit.ACRE, rate=Decimal("900"),
        needs_rain_to_open=True,
    )
    drill = Machine.objects.create(machine_type=drill_type, name="Seed drill 1", base_village=village)
    op = Operator.objects.create(name="Ramesh", phone="9000000001", hourly_pay=Decimal("150"))
    op.can_operate.add(drill_type)
    f1 = Farmer.objects.create(name="First Farmer", phone="9111111111", village=village)
    f2 = Farmer.objects.create(name="Second Farmer", phone="9222222222", village=village)
    return village, drill_type, drill, op, f1, f2


def test_reaching_threshold_schedules_in_queue_order_and_deduplicates(rain_setup, django_capture_on_commit_callbacks):
    village, drill_type, drill, op, f1, f2 = rain_setup
    today = timezone.localdate()

    b1 = Booking.objects.create(
        farmer=f1, village=village, machine_type=drill_type,
        area_value=Decimal("2"), area_unit=Booking.AreaUnit.ACRE,
        preferred_from=today + timedelta(days=1), preferred_to=today + timedelta(days=1),
        status=Booking.Status.QUEUED,
    )
    b2 = Booking.objects.create(
        farmer=f2, village=village, machine_type=drill_type,
        area_value=Decimal("2"), area_unit=Booking.AreaUnit.ACRE,
        preferred_from=today + timedelta(days=1), preferred_to=today + timedelta(days=1),
        status=Booking.Status.REQUESTED,
    )

    with mock.patch("bookings.rain.notify") as mock_notify:
        with django_capture_on_commit_callbacks(execute=True):
            record_reading(village, today, Decimal("110"))
            # Repeating the same reading does not re-notify or duplicate.
            record_reading(village, today, Decimal("110"))

    b1.refresh_from_db()
    b2.refresh_from_db()
    assert b1.status == Booking.Status.SCHEDULED
    assert b2.status == Booking.Status.SCHEDULED
    assert b1.active_assignment.slot.lower < b2.active_assignment.slot.lower
    assert mock_notify.call_count == 2
    keys = {call.kwargs["template_key"] for call in mock_notify.call_args_list}
    assert keys == {f"booking_confirmed:{b1.active_assignment.pk}", f"booking_confirmed:{b2.active_assignment.pk}"}


def test_dropping_below_threshold_requeues_only_non_overridden_future_scheduled(rain_setup, django_capture_on_commit_callbacks):
    village, drill_type, drill, op, f1, f2 = rain_setup
    today = timezone.localdate()
    record_reading(village, today, Decimal("110"), reschedule=False)

    start1 = timezone.now() + timedelta(days=1)
    start2 = timezone.now() + timedelta(days=2)
    start_ongoing = timezone.now() - timedelta(hours=1)

    b_normal = Booking.objects.create(
        farmer=f1, village=village, machine_type=drill_type,
        area_value=Decimal("2"), area_unit=Booking.AreaUnit.ACRE,
        preferred_from=today + timedelta(days=1), preferred_to=today + timedelta(days=2),
        status=Booking.Status.SCHEDULED,
    )
    a_normal = Assignment.objects.create(
        booking=b_normal, machine=drill, operator=op, slot=DateTimeTZRange(start1, start1 + timedelta(hours=2)),
    )

    b_override = Booking.objects.create(
        farmer=f2, village=village, machine_type=drill_type,
        area_value=Decimal("2"), area_unit=Booking.AreaUnit.ACRE,
        preferred_from=today + timedelta(days=2), preferred_to=today + timedelta(days=3),
        status=Booking.Status.SCHEDULED,
        notes="Rain rule overridden by office on 20 Dec at 40 mm.",
    )
    a_override = Assignment.objects.create(
        booking=b_override, machine=drill, operator=op, slot=DateTimeTZRange(start2, start2 + timedelta(hours=2)),
    )

    b_ongoing = Booking.objects.create(
        farmer=f1, village=village, machine_type=drill_type,
        area_value=Decimal("2"), area_unit=Booking.AreaUnit.ACRE,
        preferred_from=today, preferred_to=today + timedelta(days=1),
        status=Booking.Status.IN_PROGRESS,
    )
    a_ongoing = Assignment.objects.create(
        booking=b_ongoing, machine=drill, operator=op, slot=DateTimeTZRange(start_ongoing, start_ongoing + timedelta(hours=3)),
    )
    Job.objects.create(assignment=a_ongoing, start_hour_meter=Decimal("100.0"), started_at=start_ongoing)

    with mock.patch("bookings.rain.notify") as mock_notify:
        with django_capture_on_commit_callbacks(execute=True):
            result = record_reading(village, today, Decimal("40"))
            # Calling again does not re-notify or touch already-requeued booking.
            reschedule_for_rainfall(village)

    assert result is not None
    b_normal.refresh_from_db()
    a_normal.refresh_from_db()
    b_override.refresh_from_db()
    a_override.refresh_from_db()
    b_ongoing.refresh_from_db()
    a_ongoing.refresh_from_db()

    assert b_normal.status == Booking.Status.QUEUED
    assert a_normal.is_active is False
    assert b_override.status == Booking.Status.SCHEDULED
    assert a_override.is_active is True
    assert b_ongoing.status == Booking.Status.IN_PROGRESS
    assert a_ongoing.is_active is True

    assert mock_notify.call_count == 1
    assert mock_notify.call_args.kwargs["template_key"] == f"rain_requeued:{a_normal.pk}"
