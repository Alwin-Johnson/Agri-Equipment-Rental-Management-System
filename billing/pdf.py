"""Printable A4 bill PDF (WeasyPrint; needs the Pango system library, see README)."""

from types import SimpleNamespace

from django.conf import settings
from django.template.loader import render_to_string
from django.utils import timezone

from .models import Bill, BillLine
from .queries import in_dispute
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


def bill_pdf(bill) -> bytes:
    from weasyprint import HTML  # ponytail: imported here so the app still starts on machines without Pango

    lines = [
        {
            "line": line,
            "job_date": timezone.localtime(line.job.started_at).date() if line.job and line.job.started_at else None,
            "unit": UNIT_LABELS.get(line.unit, line.get_unit_display()),
        }
        for line in bill.lines.select_related("job")
    ]
    payments = [
        {"payment": p, "method": METHOD_LABELS.get(p.method, p.get_method_display())}
        for p in bill.payments.order_by("paid_at", "pk")
    ]
    total = sum((row["line"].amount for row in lines), start=type(bill.total)("0.00"))
    paid = sum((row["payment"].amount for row in payments), start=type(total)("0.00"))
    balance = total - paid
    farmer = bill.farmer
    disputed = Bill.objects.filter(in_dispute(), pk=bill.pk).exists()
    show_upi = balance > 0 and bill.status != Bill.Status.CANCELLED and bool(settings.UPI_VPA)
    html = render_to_string("billing/bill_pdf.html", {
        "bill": bill, "farmer": farmer, "lines": lines, "payments": payments,
        "total": total, "paid": paid, "balance": balance,
        "status": STATUS_LABELS.get(bill.status, bill.get_status_display()),
        "business": settings.BUSINESS_NAME,
        "address_lines": [x.strip() for x in settings.BUSINESS_ADDRESS.splitlines() if x.strip()],
        "phone": settings.BUSINESS_PHONE,
        "gstin": settings.BUSINESS_GSTIN,
        "state": settings.BUSINESS_STATE,
        "state_code": settings.BUSINESS_STATE_CODE,
        "sac": SAC_CODE,
        "total_words": rupees_in_words(total),
        "upi_vpa": settings.UPI_VPA if show_upi else "",
        "qr": payment_qr(SimpleNamespace(outstanding=balance, number=bill.number)) if show_upi else "",
        "disputed": disputed,
        "dispute_resolved": bool(bill.dispute_resolved_at),
        "fonts_dir": (settings.BASE_DIR / "static" / "fonts").as_uri(),
    })
    return HTML(string=html, base_url=str(settings.BASE_DIR)).write_pdf()
