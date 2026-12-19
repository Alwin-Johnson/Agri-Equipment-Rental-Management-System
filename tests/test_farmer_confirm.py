"""The farmer confirms or disagrees on the operator's phone, and the answer is kept once."""

from datetime import timedelta
from decimal import Decimal

import pytest
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db.backends.postgresql.psycopg_any import DateTimeTZRange
from django.test import Client
from django.utils import timezone

from bot.handlers.confirmation import _record_job_confirmation_sync
from billing.models import Bill
from billing.queries import in_dispute
from billing.services import get_bill_for_job
from bookings.models import Assignment, Booking
from core.models import Machine, Operator
from operations.models import Job
from operations.services import complete_job, record_farmer_confirmation, start_job

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32


@pytest.fixture
def operator_user(django_user_model, db):
    user = django_user_model.objects.create_user(username="ravi", password="test-password")
    user.groups.add(Group.objects.get(name="Operator"))
    return user


@pytest.fixture
def operator(operator_user):
    return Operator.objects.create(name="Ravi", phone="9000000010", hourly_pay=Decimal("250"), user=operator_user)


@pytest.fixture
def op_client(operator):
    client = Client()
    client.force_login(operator.user)
    return client


@pytest.fixture
def other_client(django_user_model, db):
    user = django_user_model.objects.create_user(username="other", password="test-password")
    user.groups.add(Group.objects.get(name="Operator"))
    Operator.objects.create(name="Other", phone="9000000011", hourly_pay=Decimal("1"), user=user)
    client = Client()
    client.force_login(user)
    return client


def make_assignment(farmer, machine_type, operator):
    today = timezone.localdate()
    booking = Booking.objects.create(
        farmer=farmer, machine_type=machine_type, village=farmer.village, area_value=Decimal("4"),
        area_unit=Booking.AreaUnit.ACRE, preferred_from=today, preferred_to=today, status=Booking.Status.SCHEDULED,
    )
    start = timezone.now().replace(minute=0, second=0, microsecond=0)
    return Assignment.objects.create(
        booking=booking, machine=Machine.objects.create(name=f"Drill {booking.pk}", machine_type=machine_type),
        operator=operator, slot=DateTimeTZRange(start, start + timedelta(hours=2)),
    )


@pytest.fixture
def completed_job(farmer, machine_type, operator):
    assignment = make_assignment(farmer, machine_type, operator)
    return complete_job(start_job(assignment, Decimal("100")), Decimal("103"), Decimal("4"))


@pytest.fixture
def started_job(farmer, machine_type, operator):
    return start_job(make_assignment(farmer, machine_type, operator), Decimal("100"))


def url(job):
    return f"/operator/api/jobs/{job.pk}/farmer-confirm/"


def signature():
    return SimpleUploadedFile("sig.png", PNG, content_type="image/png")


def test_confirm_with_signature_is_recorded_from_the_phone(op_client, completed_job):
    response = op_client.post(url(completed_job), {"decision": "confirm", "signature": signature()})
    assert response.status_code == 200
    body = response.json()
    assert body["farmer_confirmation"] == "CONFIRMED" and body["confirmed_via"] == "OPERATOR_PHONE"
    assert "replayed" not in body
    completed_job.refresh_from_db()
    assert completed_job.farmer_confirmation == Job.FarmerConfirmation.CONFIRMED
    assert completed_job.confirmed_at is not None
    assert completed_job.farmer_signature.name.startswith("jobs/signatures/")
    assert not Bill.objects.filter(in_dispute(), pk=get_bill_for_job(completed_job).pk).exists()


def test_confirm_without_signature_is_refused(op_client, completed_job):
    response = op_client.post(url(completed_job), {"decision": "confirm"})
    assert response.status_code == 400
    completed_job.refresh_from_db()
    assert completed_job.farmer_confirmation == Job.FarmerConfirmation.PENDING


def test_dispute_with_reason_reuses_the_dispute_effects(op_client, completed_job):
    response = op_client.post(url(completed_job), {"decision": "dispute", "reason": "Only 3 acres, not 4"})
    assert response.status_code == 200
    assert response.json()["farmer_confirmation"] == "DISPUTED" and response.json()["confirmed_via"] == "OPERATOR_PHONE"
    completed_job.refresh_from_db()
    assert completed_job.farmer_confirmation == Job.FarmerConfirmation.DISPUTED
    assert "Only 3 acres, not 4" in completed_job.notes
    assert Bill.objects.filter(in_dispute(), pk=get_bill_for_job(completed_job).pk).exists()


def test_dispute_without_reason_is_refused(op_client, completed_job):
    assert op_client.post(url(completed_job), {"decision": "dispute", "reason": "   "}).status_code == 400
    completed_job.refresh_from_db()
    assert completed_job.farmer_confirmation == Job.FarmerConfirmation.PENDING


def test_unknown_decision_is_refused(op_client, completed_job):
    assert op_client.post(url(completed_job), {"decision": "maybe"}).status_code == 400


def test_other_operators_job_is_not_found(other_client, completed_job):
    assert other_client.post(url(completed_job), {"decision": "confirm", "signature": signature()}).status_code == 404


def test_job_not_yet_completed_is_a_conflict(op_client, started_job):
    response = op_client.post(url(started_job), {"decision": "confirm", "signature": signature()})
    assert response.status_code == 409
    started_job.refresh_from_db()
    assert started_job.farmer_confirmation == Job.FarmerConfirmation.PENDING


def test_same_decision_replayed_is_answered_without_writing_again(op_client, completed_job):
    first = op_client.post(url(completed_job), {"decision": "confirm", "signature": signature()}).json()
    completed_job.refresh_from_db()
    stamped = completed_job.confirmed_at
    again = op_client.post(url(completed_job), {"decision": "confirm", "signature": signature()})
    assert again.status_code == 200 and again.json()["replayed"] is True
    assert again.json()["confirmed_at"] == first["confirmed_at"]
    completed_job.refresh_from_db()
    assert completed_job.confirmed_at == stamped


def test_conflicting_decision_after_telegram_dispute_is_a_conflict(op_client, completed_job):
    record_farmer_confirmation(completed_job, Job.FarmerConfirmation.DISPUTED, via=Job.ConfirmedVia.TELEGRAM)
    response = op_client.post(url(completed_job), {"decision": "confirm", "signature": signature()})
    assert response.status_code == 409
    completed_job.refresh_from_db()
    assert completed_job.farmer_confirmation == Job.FarmerConfirmation.DISPUTED
    assert completed_job.confirmed_via == Job.ConfirmedVia.TELEGRAM


def test_telegram_tap_after_phone_confirmation_changes_nothing(completed_job):
    farmer_id = completed_job.assignment.booking.farmer_id
    record_farmer_confirmation(completed_job, Job.FarmerConfirmation.CONFIRMED, via=Job.ConfirmedVia.OPERATOR_PHONE)
    assert _record_job_confirmation_sync(farmer_id, completed_job.pk, "bad") == "already_confirmed"
    completed_job.refresh_from_db()
    assert completed_job.farmer_confirmation == Job.FarmerConfirmation.CONFIRMED
    assert completed_job.confirmed_via == Job.ConfirmedVia.OPERATOR_PHONE


def test_telegram_confirm_records_telegram_as_the_source(completed_job):
    farmer_id = completed_job.assignment.booking.farmer_id
    assert _record_job_confirmation_sync(farmer_id, completed_job.pk, "ok") == "ok"
    completed_job.refresh_from_db()
    assert completed_job.farmer_confirmation == Job.FarmerConfirmation.CONFIRMED
    assert completed_job.confirmed_via == Job.ConfirmedVia.TELEGRAM


def test_bill_pdf_shows_the_phone_confirmation_with_signature(op_client, completed_job, settings, tmp_path):
    pytest.importorskip("weasyprint")
    from billing.pdf import bill_pdf
    from billing.models import Bill as BillModel

    settings.MEDIA_ROOT = tmp_path
    op_client.post(url(completed_job), {"decision": "confirm", "signature": signature()})
    completed_job.refresh_from_db()
    bill = get_bill_for_job(completed_job)
    from io import BytesIO

    PdfReader = pytest.importorskip("pypdf").PdfReader
    pdf = bill_pdf(BillModel.objects.get(pk=bill.pk))
    assert pdf.startswith(b"%PDF")
    assert "Confirmed by farmer on" in PdfReader(BytesIO(pdf)).pages[0].extract_text()
