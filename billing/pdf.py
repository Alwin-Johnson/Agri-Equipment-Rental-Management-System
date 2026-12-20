"""Printable A4 bill PDF (WeasyPrint; needs the Pango system library, see README)."""

from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from django.conf import settings
from django.template.loader import render_to_string
from django.templatetags.static import static
from django.utils import timezone

from operations.models import Job

from .models import Bill, BillLine
from .queries import UNPAID, in_dispute, with_balances
from .upi import payment_qr
from .words import rupees_in_words

STATUS_LABELS = {
    Bill.Status.DRAFT: "ड्राफ़्ट / Draft",
    Bill.Status.ISSUED: "जारी / Issued",
    Bill.Status.PARTLY_PAID: "आंशिक भुगतान / Partly paid",
    Bill.Status.PAID: "भुगतान हो गया / Paid",
    Bill.Status.CANCELLED: "रद्द / Cancelled",
}
UNIT_LABELS = {
    BillLine.Unit.HOUR: "घंटा / hour",
    BillLine.Unit.ACRE: "एकड़ / acre",
    BillLine.Unit.DAY: "दिन / day",
    BillLine.Unit.FLAT: "एकमुश्त / flat",
}
SAC_CODE = "9986"  # heading for support services to agriculture; no unverified sub-code is printed
METHOD_LABELS = {"CASH": "नकद / Cash", "UPI": "UPI", "OTHER": "अन्य / Other"}


def line_rows(bill):
    return [
        {
            "line": line,
            "job_date": timezone.localtime(line.job.started_at).date() if line.job and line.job.started_at else None,
            "unit": UNIT_LABELS.get(line.unit, line.get_unit_display()),
        }
        for line in bill.lines.select_related("job")
    ]


def business_details():
    return {
        "business": settings.BUSINESS_NAME,
        "address_lines": [x.strip() for x in settings.BUSINESS_ADDRESS.splitlines() if x.strip()],
        "phone": settings.BUSINESS_PHONE,
        "gstin": settings.BUSINESS_GSTIN,
    }


def to_pdf(html) -> bytes:
    from weasyprint import HTML  # ponytail: imported here so the app still starts on machines without Pango

    return HTML(string=html, base_url=str(settings.BASE_DIR)).write_pdf()


def statement_html(farmer, *, for_pdf=False, back_url="", pdf_url="") -> str:
    """One document for everything a farmer still owes: each unpaid bill with its jobs, acres and hours."""
    bills = list(
        with_balances(Bill.objects.filter(farmer=farmer, status__in=UNPAID))
        .filter(outstanding__gt=0).order_by("issued_on", "pk")
    )
    disputed = set(Bill.objects.filter(in_dispute(), pk__in=[bill.pk for bill in bills]).values_list("pk", flat=True))
    total = sum((bill.total_amount for bill in bills), start=Decimal("0.00"))
    paid = sum((bill.paid_amount for bill in bills), start=Decimal("0.00"))
    balance = total - paid
    show_upi = balance > 0 and bool(settings.UPI_VPA)
    return render_to_string("billing/statement_pdf.html", {
        **business_details(),
        "farmer": farmer, "today": timezone.localdate(),
        "bills": [{"bill": bill, "lines": line_rows(bill), "disputed": bill.pk in disputed} for bill in bills],
        "total": total, "paid": paid, "balance": balance, "balance_words": rupees_in_words(balance),
        "upi_vpa": settings.UPI_VPA if show_upi else "",
        "qr": payment_qr(SimpleNamespace(outstanding=balance, number=f"{farmer.name} statement")) if show_upi else "",
        "for_pdf": for_pdf, "back_url": back_url, "pdf_url": pdf_url,
        "fonts_dir": (settings.BASE_DIR / "static" / "fonts").as_uri() if for_pdf else static("fonts"),
    })


def statement_pdf(farmer) -> bytes:
    return to_pdf(statement_html(farmer, for_pdf=True))


def bill_pdf(bill) -> bytes:
    lines = line_rows(bill)
    payments = [
        {"payment": p, "method": METHOD_LABELS.get(p.method, p.get_method_display())}
        for p in bill.payments.order_by("paid_at", "pk")
    ]
    total = sum((row["line"].amount for row in lines), start=type(bill.total)("0.00"))
    paid = sum((row["payment"].amount for row in payments), start=type(total)("0.00"))
    balance = total - paid
    farmer = bill.farmer
    disputed = Bill.objects.filter(in_dispute(), pk=bill.pk).exists()
    confirmed_line = next((row["line"] for row in lines if row["line"].job and row["line"].job.confirmed_via == Job.ConfirmedVia.OPERATOR_PHONE
                           and row["line"].job.farmer_confirmation == Job.FarmerConfirmation.CONFIRMED), None)
    confirmed_job = confirmed_line.job if confirmed_line else None
    signature_path = confirmed_job.farmer_signature.path if confirmed_job and confirmed_job.farmer_signature else ""
    signature_uri = ""
    if signature_path and Path(signature_path).is_file():
        signature_uri = Path(signature_path).as_uri()
    show_upi = balance > 0 and bill.status != Bill.Status.CANCELLED and bool(settings.UPI_VPA)
    html = render_to_string("billing/bill_pdf.html", {
        "bill": bill, "farmer": farmer, "lines": lines, "payments": payments,
        "total": total, "paid": paid, "balance": balance,
        "status": STATUS_LABELS.get(bill.status, bill.get_status_display()),
        **business_details(),
        "state": settings.BUSINESS_STATE,
        "state_code": settings.BUSINESS_STATE_CODE,
        "sac": SAC_CODE,
        "total_words": rupees_in_words(total),
        "upi_vpa": settings.UPI_VPA if show_upi else "",
        "qr": payment_qr(SimpleNamespace(outstanding=balance, number=bill.number)) if show_upi else "",
        "disputed": disputed,
        "dispute_resolved": bool(bill.dispute_resolved_at),
        "confirmed_on": timezone.localtime(confirmed_job.confirmed_at).strftime("%d %b %Y") if confirmed_job and confirmed_job.confirmed_at else "",
        "signature_uri": signature_uri,
        "fonts_dir": (settings.BASE_DIR / "static" / "fonts").as_uri(),
    })
    return to_pdf(html)
