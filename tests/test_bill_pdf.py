from datetime import date
from decimal import Decimal
from io import BytesIO

import pytest
from asgiref.sync import async_to_sync
from django.contrib.auth.models import Group, User
from django.urls import reverse
from django.utils import timezone

from billing.models import Bill, BillLine, Payment
from billing.pdf import bill_pdf
from core.models import Farmer, Village
from tests.test_bot_e2e import FakeTelegramRequest, _drive_app, _inline_callbacks, _inline_labels, _UpdateFactory


@pytest.fixture
def hindi_farmer(farmer):
    farmer.name = "रामप्रसाद पटेल"
    farmer.save(update_fields=["name"])
    return farmer


@pytest.fixture
def bill(hindi_farmer):
    bill = Bill.objects.create(
        farmer=hindi_farmer, issued_on=date(2026, 12, 1), due_date=date(2026, 12, 15), status=Bill.Status.PARTLY_PAID,
    )
    BillLine.objects.create(bill=bill, description="Tractor 1", quantity=Decimal("3.5"), unit="HOUR", rate=Decimal("900"))
    BillLine.objects.create(bill=bill, description="Seed drill", quantity=Decimal("12"), unit="ACRE", rate=Decimal("1500"))
    BillLine.objects.create(bill=bill, description="Sprayer", quantity=Decimal("2"), unit="DAY", rate=Decimal("700"))
    Payment.objects.create(bill=bill, amount=Decimal("5000"), method=Payment.Method.UPI, paid_at=timezone.now())
    return bill


def _login(client, group):
    user = User.objects.create_user(f"u-{group}", password="x")
    user.groups.add(Group.objects.get_or_create(name=group)[0])
    client.force_login(user)


def test_bill_pdf_is_a_pdf(bill):
    assert bill_pdf(bill).startswith(b"%PDF")


def test_bill_pdf_text_has_number_and_total(bill):
    PdfReader = pytest.importorskip("pypdf").PdfReader
    text = PdfReader(BytesIO(bill_pdf(bill))).pages[0].extract_text()
    assert bill.number in text
    assert "₹22,550" in text.replace(" ", "")


def test_staff_gets_inline_pdf(client, bill):
    _login(client, "Admin")
    response = client.get(reverse("billing:pdf", args=[bill.pk]))
    assert response.status_code == 200
    assert response["Content-Type"] == "application/pdf"
    assert response["Content-Disposition"] == f'inline; filename="{bill.number}.pdf"'
    assert response.content.startswith(b"%PDF")


def test_download_flag_makes_an_attachment(client, bill):
    _login(client, "Owner")
    response = client.get(reverse("billing:pdf", args=[bill.pk]) + "?download=1")
    assert response["Content-Disposition"] == f'attachment; filename="{bill.number}.pdf"'


def test_anonymous_is_sent_to_login(client, bill):
    response = client.get(reverse("billing:pdf", args=[bill.pk]))
    assert response.status_code == 302
    assert "/login/" in response["Location"]


def test_other_roles_get_the_same_answer_as_bill_detail(client, bill):
    _login(client, "Operator")
    detail = client.get(reverse("billing:detail", args=[bill.pk]))
    pdf = client.get(reverse("billing:pdf", args=[bill.pk]))
    assert pdf.status_code == detail.status_code == 403


def test_missing_bill_is_404(client, bill):
    _login(client, "Admin")
    assert client.get(reverse("billing:pdf", args=[bill.pk + 999])).status_code == 404


def test_detail_page_shows_the_download_button(client, bill):
    _login(client, "Admin")
    html = client.get(reverse("billing:detail", args=[bill.pk])).content.decode()
    assert "Download PDF" in html
    assert reverse("billing:pdf", args=[bill.pk]) in html


class DocumentCapturingRequest(FakeTelegramRequest):
    async def do_request(self, url, method, request_data=None, *args, **kwargs):
        if url.endswith("/sendDocument") and request_data is not None:
            files = {name: value for name, value in (request_data.multipart_data or {}).items()}
            self.documents = getattr(self, "documents", [])
            self.documents.append((dict(request_data.parameters), files))
        return await super().do_request(url, method, request_data, *args, **kwargs)


@pytest.fixture
def linked(hindi_farmer):
    hindi_farmer.telegram_chat_id = 111
    hindi_farmer.preferred_language = Farmer.Language.ENGLISH
    hindi_farmer.save(update_fields=["telegram_chat_id", "preferred_language"])
    return hindi_farmer


@pytest.mark.django_db(transaction=True)
def test_bills_screen_has_a_pdf_button_and_keeps_back(linked, bill):
    fake = DocumentCapturingRequest()
    updates = _UpdateFactory()

    async def scenario(feed):
        await feed(updates.callback(111, "menu:bills", language_code="en"))

    async_to_sync(_drive_app)(fake, scenario)
    screen = fake.screens(111)[-1]
    assert f"bill:pdf:{bill.pk}" in _inline_callbacks(screen)
    assert "menu:home" in _inline_callbacks(screen)
    assert any("PDF" in label for label in _inline_labels(screen))


@pytest.mark.django_db(transaction=True)
def test_tapping_own_bill_sends_the_document(linked, bill):
    fake = DocumentCapturingRequest()
    updates = _UpdateFactory()

    async def scenario(feed):
        await feed(updates.callback(111, "menu:bills", language_code="en"))
        await feed(updates.callback(111, f"bill:pdf:{bill.pk}", language_code="en"))

    async_to_sync(_drive_app)(fake, scenario)
    assert len(fake.documents) == 1
    params, files = fake.documents[0]
    assert params["chat_id"] == 111
    assert "Bill " + bill.number in params["caption"]
    filename, content = next(iter(files.values()))[:2]
    assert filename == f"{bill.number}.pdf"
    assert content.startswith(b"%PDF")


@pytest.mark.django_db(transaction=True)
def test_another_farmers_bill_is_refused(linked, bill):
    other_village = Village.objects.get(pk=linked.village_id)
    other = Farmer.objects.create(name="Other", phone="9000000002", village=other_village)
    theirs = Bill.objects.create(farmer=other, issued_on=date(2026, 12, 1), due_date=date(2026, 12, 15))
    BillLine.objects.create(bill=theirs, description="x", quantity=1, unit="DAY", rate=100)
    fake = DocumentCapturingRequest()
    updates = _UpdateFactory()

    async def scenario(feed):
        await feed(updates.callback(111, f"bill:pdf:{theirs.pk}", language_code="en"))

    async_to_sync(_drive_app)(fake, scenario)
    assert not hasattr(fake, "documents")
    assert not [c for c in fake.calls if c[0] == "sendDocument"]
    alerts = [p for m, p in fake.calls if m == "answerCallbackQuery"]
    assert alerts and alerts[-1].get("show_alert")
