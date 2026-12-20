from datetime import timedelta
from decimal import Decimal
from unittest import mock

import pytest
from django.db.backends.postgresql.psycopg_any import DateTimeTZRange
from django.utils import timezone

from bookings.forms import ready_machines
from bookings.models import Assignment, Booking
from bookings.scheduler import propose
from core.models import District, Farmer, Machine, MachineType, Operator, Village
from notifications.models import NotificationLog
from operations.services import report_breakdown


@pytest.fixture
def setup_fleet(db):
    district = District.objects.create(name="Indore", bigha_to_acre=Decimal("0.6198"))
    village = Village.objects.create(name="Simrol", district=district, lat=Decimal("22.5189"), lng=Decimal("75.9237"))
    tractor_type = MachineType.objects.create(
        name="Tractor", code="tractor", billing_unit=MachineType.BillingUnit.HOUR, rate=Decimal("1000"),
    )
    drill_type = MachineType.objects.create(
        name="Seed drill", code="seed-drill", billing_unit=MachineType.BillingUnit.ACRE, rate=Decimal("900"),
        requires_machine_type=tractor_type,
    )
    t1 = Machine.objects.create(machine_type=tractor_type, name="Tractor 1", base_village=village)
    drill1 = Machine.objects.create(machine_type=drill_type, name="Seed drill 1", base_village=village)
    op = Operator.objects.create(name="Ramesh", phone="9000000001", hourly_pay=Decimal("150"))
    op.can_operate.add(tractor_type, drill_type)
    f_sched = Farmer.objects.create(name="Scheduled Farmer", phone="9111111111", village=village)
    f_wait = Farmer.objects.create(name="Waiting Farmer", phone="9222222222", village=village)
    return village, tractor_type, drill_type, t1, drill1, op, f_sched, f_wait


def test_breakdown_notifies_companion_and_waiting_farmers_when_none_available(setup_fleet, django_capture_on_commit_callbacks):
    village, tractor_type, drill_type, t1, drill1, op, f_sched, f_wait = setup_fleet
    today = timezone.localdate()
    start = timezone.now() + timedelta(hours=2)
    end = start + timedelta(hours=2)

    b_sched = Booking.objects.create(
        farmer=f_sched, village=village, machine_type=drill_type,
        area_value=Decimal("2"), area_unit=Booking.AreaUnit.ACRE,
        preferred_from=today, preferred_to=today + timedelta(days=1),
        status=Booking.Status.SCHEDULED,
    )
    a_sched = Assignment.objects.create(
        booking=b_sched, machine=drill1, companion_machine=t1, operator=op, slot=DateTimeTZRange(start, end),
    )

    b_wait = Booking.objects.create(
        farmer=f_wait, village=village, machine_type=drill_type,
        area_value=Decimal("2"), area_unit=Booking.AreaUnit.ACRE,
        preferred_from=today, preferred_to=today + timedelta(days=2),
        status=Booking.Status.QUEUED,
    )

    with mock.patch("operations.services.notify_staff"), mock.patch("operations.services.notify") as mock_notify:
        with django_capture_on_commit_callbacks(execute=True):
            breakdown = report_breakdown(t1, "Clutch failure", reported_by=op)

    t1.refresh_from_db()
    b_sched.refresh_from_db()
    a_sched.refresh_from_db()
    b_wait.refresh_from_db()

    assert t1.status == Machine.Status.BROKEN
    assert not ready_machines(tractor_type).filter(pk=t1.pk).exists()
    assert b_sched.status == Booking.Status.SCHEDULED
    assert a_sched.is_active is True
    assert b_wait.status == Booking.Status.QUEUED

    sent_keys = {call.kwargs["template_key"] for call in mock_notify.call_args_list}
    assert f"breakdown_booking:{breakdown.pk}:{a_sched.pk}" in sent_keys
    assert f"breakdown_waiting:{breakdown.pk}:{b_wait.pk}" in sent_keys


def test_breakdown_skips_waiting_notice_when_alternative_is_available(setup_fleet, django_capture_on_commit_callbacks):
    village, tractor_type, drill_type, t1, drill1, op, f_sched, f_wait = setup_fleet
    t2 = Machine.objects.create(machine_type=tractor_type, name="Tractor 2", base_village=village)
    today = timezone.localdate()

    b_wait = Booking.objects.create(
        farmer=f_wait, village=village, machine_type=drill_type,
        area_value=Decimal("2"), area_unit=Booking.AreaUnit.ACRE,
        preferred_from=today, preferred_to=today + timedelta(days=2),
        status=Booking.Status.REQUESTED,
    )

    with mock.patch("operations.services.notify_staff"), mock.patch("operations.services.notify") as mock_notify:
        with django_capture_on_commit_callbacks(execute=True):
            breakdown = report_breakdown(t1, "Radiator leak", reported_by=op)

    assert mock_notify.call_count == 0
    assert list(ready_machines(tractor_type)) == [t2]
    proposal = propose(b_wait)
    assert proposal is not None
    assert proposal.companion_machine == t2
    assert NotificationLog.objects.filter(template_key=f"breakdown_waiting:{breakdown.pk}:{b_wait.pk}").count() == 0
