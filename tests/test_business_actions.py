import csv
from datetime import timedelta
from decimal import Decimal
from io import StringIO

import pytest
from django.contrib.auth.models import Group
from django.urls import reverse
from django.utils import timezone

from billing.models import Loan, LoanPayment, SubsidyClaim
from core.models import Machine
from operations.models import DieselFill

TODAY = timezone.localdate()


@pytest.fixture
def owner(client, django_user_model, db):
    user = django_user_model.objects.create_user(username="boss")
    user.groups.add(Group.objects.get(name="Owner"))
    client.force_login(user)
    return client


@pytest.fixture
def office_client(django_user_model, db):
    from django.test import Client
    user = django_user_model.objects.create_user(username="clerk")
    user.groups.add(Group.objects.get(name="Admin"))
    client = Client()
    client.force_login(user)
    return client


@pytest.fixture
def machine(machine_type):
    return Machine.objects.create(name="=Seed drill 1", machine_type=machine_type)


@pytest.fixture
def loan(machine):
    return Loan.objects.create(
        machine=machine, lender="SBI", principal=Decimal("500000"), emi_amount=Decimal("12500.00"),
        emi_day_of_month=5, start_date=TODAY - timedelta(days=60), tenure_months=36,
    )


@pytest.fixture
def claim(machine):
    return SubsidyClaim.objects.create(machine=machine, amount_claimed=Decimal("200000.00"), status="SUBMITTED")


# CSV

def test_csv_export_has_one_row_per_machine_with_plain_numbers(owner, machine):
    DieselFill.objects.create(machine=machine, litres=Decimal("10.00"), cost=Decimal("950.50"), filled_at=timezone.now())
    response = owner.get(reverse("business-export"), {"period": "week"})
    assert response.status_code == 200
    assert response["Content-Type"].startswith("text/csv")
    assert "attachment" in response["Content-Disposition"] and "week" in response["Content-Disposition"]
    rows = list(csv.reader(StringIO(response.content.decode())))
    assert rows[0] == ["Machine", "Income", "Diesel", "Service", "Operator pay", "Booked hours", "Profit"]
    assert rows[1][0] == "'=Seed drill 1"  # a formula-looking name is neutralised
    assert rows[1][1:] == ["0.00", "950.50", "0.00", "0.00", "0.00", "-950.50"]


def test_csv_export_is_owner_only(client, office_client, owner):
    url = reverse("business-export")
    assert office_client.get(url).status_code == 403
    client.logout()
    assert client.get(url).status_code == 302


def test_business_page_links_to_the_export(owner):
    assert f'{reverse("business-export")}?period=week' in owner.get(reverse("business")).content.decode()


# Loan payments

def test_owner_records_a_loan_payment_from_the_dialog(owner, loan):
    page = owner.get(reverse("business"), {"tab": "loans"}).content.decode()
    assert f'id="loan-pay-{loan.pk}"' in page and "Record payment" in page and "12500" in page
    response = owner.post(
        reverse("loan-payment", args=[loan.pk]) + "?period=season", {"paid_on": TODAY.isoformat(), "amount": "12500.00"}, follow=True,
    )
    payment = LoanPayment.objects.get()
    assert payment.loan == loan and payment.amount == Decimal("12500.00") and payment.paid_on == TODAY
    assert response.redirect_chain[-1][0] == "/business/?period=season&tab=loans"
    assert "Recorded ₹12,500" in " ".join(str(m) for m in response.context["messages"])
    # The paid EMI now shows on the page.
    assert response.context["loans"][0]["status"] == "Paid"


@pytest.mark.parametrize("data", [
    {"paid_on": "", "amount": "100"},
    {"paid_on": (TODAY + timedelta(days=1)).isoformat(), "amount": "100"},
    {"paid_on": TODAY.isoformat(), "amount": "0"},
    {"paid_on": TODAY.isoformat(), "amount": "-5"},
    {"paid_on": TODAY.isoformat(), "amount": "abc"},
])
def test_bad_loan_payments_are_refused(owner, loan, data):
    response = owner.post(reverse("loan-payment", args=[loan.pk]), data, follow=True)
    assert not LoanPayment.objects.exists()
    assert any(m.level_tag == "error" for m in response.context["messages"])


def test_loan_payment_is_owner_only_and_post_only(client, office_client, owner, loan):
    url = reverse("loan-payment", args=[loan.pk])
    data = {"paid_on": TODAY.isoformat(), "amount": "100"}
    assert office_client.post(url, data).status_code == 403
    assert owner.get(url).status_code == 405
    client.logout()
    assert client.post(url, data).status_code == 302
    assert not LoanPayment.objects.exists()


# Subsidy claims

def test_claim_moves_submitted_to_approved_to_received(owner, claim):
    url = reverse("claim-status", args=[claim.pk])
    page = owner.get(reverse("business"), {"tab": "loans"}).content.decode()
    assert "Mark approved" in page and "Mark rejected" in page and "Mark received" not in page
    owner.post(url, {"status": "APPROVED"})
    claim.refresh_from_db()
    assert claim.status == "APPROVED" and claim.received_on is None
    assert "Mark received" in owner.get(reverse("business"), {"tab": "loans"}).content.decode()
    owner.post(url, {"status": "RECEIVED"})
    claim.refresh_from_db()
    assert claim.status == "RECEIVED" and claim.received_on == TODAY
    assert "Mark " not in owner.get(reverse("business"), {"tab": "loans"}).content.decode().split("Subsidy claims")[1]


def test_claim_cannot_skip_steps_or_go_back(owner, claim):
    url = reverse("claim-status", args=[claim.pk])
    response = owner.post(url, {"status": "RECEIVED"}, follow=True)  # skips APPROVED
    claim.refresh_from_db()
    assert claim.status == "SUBMITTED"
    assert any(m.level_tag == "error" for m in response.context["messages"])
    owner.post(url, {"status": "DRAFT"})
    owner.post(url, {"status": "nonsense"})
    claim.refresh_from_db()
    assert claim.status == "SUBMITTED"


def test_draft_claim_can_be_submitted_and_dates_are_stamped(owner, machine):
    draft = SubsidyClaim.objects.create(machine=machine, amount_claimed=Decimal("1.00"))
    owner.post(reverse("claim-status", args=[draft.pk]), {"status": "SUBMITTED"})
    draft.refresh_from_db()
    assert draft.status == "SUBMITTED" and draft.submitted_on == TODAY


def test_rejected_claim_is_final(owner, claim):
    url = reverse("claim-status", args=[claim.pk])
    owner.post(url, {"status": "REJECTED"})
    owner.post(url, {"status": "APPROVED"})
    claim.refresh_from_db()
    assert claim.status == "REJECTED"


def test_claim_status_is_owner_only(client, office_client, owner, claim):
    url = reverse("claim-status", args=[claim.pk])
    assert office_client.post(url, {"status": "APPROVED"}).status_code == 403
    client.logout()
    assert client.post(url, {"status": "APPROVED"}).status_code == 302
    claim.refresh_from_db()
    assert claim.status == "SUBMITTED"
