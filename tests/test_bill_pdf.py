from datetime import date
from decimal import Decimal
from io import BytesIO

import pytest
from asgiref.sync import async_to_sync
from django.contrib.auth.models import Group, User
from django.core.exceptions import ImproperlyConfigured
from django.template.loader import render_to_string
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from billing.models import Bill, BillLine, Payment
from billing.pdf import bill_pdf
from config.gstin import clean_gstin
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


GSTIN = "23ABCDE1234F1Z5"


def _capture_html(bill, monkeypatch):
    seen = {}
    real = render_to_string

    def spy(name, context=None, *args, **kwargs):
        html = real(name, context, *args, **kwargs)
        seen["html"] = html
        seen["context"] = context
        return html

    monkeypatch.setattr("billing.pdf.render_to_string", spy)
    assert bill_pdf(bill).startswith(b"%PDF")
    return seen


def test_with_gstin_it_is_a_bill_of_supply(bill, monkeypatch):
    with override_settings(BUSINESS_GSTIN=GSTIN):
        seen = _capture_html(bill, monkeypatch)
    assert "Bill of Supply" in seen["html"]
    assert f"GSTIN: {GSTIN}" in seen["html"]
    assert "Not registered under GST" not in seen["html"]


def test_without_gstin_it_is_a_plain_bill(bill, monkeypatch):
    with override_settings(BUSINESS_GSTIN=""):
        seen = _capture_html(bill, monkeypatch)
    assert "Bill of Supply" not in seen["html"]
    assert "GSTIN:" not in seen["html"]
    assert "Not registered under GST" in seen["html"]


def test_bill_shows_sac_words_place_of_supply_and_signature(bill, monkeypatch):
    seen = _capture_html(bill, monkeypatch)
    html = seen["html"]
    assert html.count("9986") == 3
    assert "Rupees Twenty-Two Thousand Five Hundred Fifty Only" in html
    assert "Place of supply: Madhya Pradesh (23)" in html
    assert "Sl. No. 54(d)" in html
    assert "Authorised signatory" in html
    assert "computer-generated bill" in html


@override_settings(BUSINESS_NAME="Test Rentals", BUSINESS_ADDRESS="1 Main Rd\nIndore", BUSINESS_PHONE="9111111111")
def test_supplier_block_prints_what_is_set(bill, monkeypatch):
    html = _capture_html(bill, monkeypatch)["html"]
    assert "Test Rentals" in html and "1 Main Rd" in html and "Indore" in html and "9111111111" in html


@override_settings(BUSINESS_ADDRESS="", BUSINESS_PHONE="")
def test_empty_supplier_details_are_not_printed(bill, monkeypatch):
    assert "Phone:" not in _capture_html(bill, monkeypatch)["html"]


def test_bill_pdf_renders_with_and_without_gstin(bill):
    for gstin in (GSTIN, ""):
        with override_settings(BUSINESS_GSTIN=gstin):
            assert bill_pdf(bill).startswith(b"%PDF")


def test_clean_gstin_uppercases_and_strips():
    assert clean_gstin("  23abcde1234f1z5 ") == GSTIN
    assert clean_gstin("") == ""
    assert clean_gstin("   ") == ""


@pytest.mark.parametrize("bad", ["23ABCDE1234F1Z", "23ABCDE1234F1Z55", "ABABCDE1234F1Z5", "23ABCDE1234F1X5", "23ABCDE12345F1Z5", "23ABCDE1234F0Z5", "23-ABCDE1234F1Z5"])
def test_clean_gstin_rejects_malformed(bad):
    with pytest.raises(ImproperlyConfigured):
        clean_gstin(bad)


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


def _run_settings(monkeypatch, **env):
    import runpy
    from pathlib import Path

    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return runpy.run_path(str(Path("config/settings.py").resolve()))


def test_literal_backslash_n_in_address_becomes_a_line_break(monkeypatch):
    ns = _run_settings(monkeypatch, BUSINESS_ADDRESS=r"Near Krishi Upaj Mandi, Simrol Road\nSimrol, Indore district")
    assert ns["BUSINESS_ADDRESS"] == "Near Krishi Upaj Mandi, Simrol Road\nSimrol, Indore district"


def test_business_name_takes_priority_over_upi_payee_name(monkeypatch):
    ns = _run_settings(monkeypatch, BUSINESS_NAME="Own Name", UPI_PAYEE_NAME="Payee")
    assert ns["BUSINESS_NAME"] == "Own Name"
    ns = _run_settings(monkeypatch, BUSINESS_NAME="", UPI_PAYEE_NAME="Payee")
    assert ns["BUSINESS_NAME"] == "Payee"


@override_settings(BUSINESS_ADDRESS="Near Mandi, Simrol Road\nSimrol, Indore district")
def test_each_address_line_is_printed_on_its_own_line(bill, monkeypatch):
    seen = _capture_html(bill, monkeypatch)
    assert seen["context"]["address_lines"] == ["Near Mandi, Simrol Road", "Simrol, Indore district"]
    assert '<div class="sub">Near Mandi, Simrol Road</div>' in seen["html"]
    assert '<div class="sub">Simrol, Indore district</div>' in seen["html"]


def test_detail_page_has_a_view_link_that_opens_in_a_new_tab(client, bill):
    _login(client, "Admin")
    html = client.get(reverse("billing:detail", args=[bill.pk])).content.decode()
    url = reverse("billing:pdf", args=[bill.pk])
    assert f'<a class="btn" href="{url}" target="_blank" rel="noopener">View PDF</a>' in html


def test_detail_page_has_a_download_link(client, bill):
    _login(client, "Admin")
    html = client.get(reverse("billing:detail", args=[bill.pk])).content.decode()
    url = reverse("billing:pdf", args=[bill.pk])
    assert f'href="{url}?download=1">Download PDF</a>' in html
    assert html.index("View PDF") < html.index("Download PDF")


def test_bills_list_has_view_and_download_links_for_a_bill(client, bill):
    _login(client, "Admin")
    html = client.get(reverse("billing:list") + "?status=all").content.decode()
    url = reverse("billing:pdf", args=[bill.pk])
    assert f'<a class="link" href="{url}" target="_blank" rel="noopener"' in html
    assert f'<a class="link" href="{url}?download=1"' in html
