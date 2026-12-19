from io import BytesIO
from urllib.parse import urlencode

import segno
from django.conf import settings
from django.utils.safestring import mark_safe

from dashboard.templatetags.ks import inr


def payment_qr(bill):
    uri = "upi://pay?" + urlencode({
        "pa": settings.UPI_VPA, "pn": settings.UPI_PAYEE_NAME,
        "am": f"{bill.outstanding:.2f}", "cu": "INR", "tn": bill.number,
    })
    output = BytesIO()
    segno.make_qr(uri).save(
        output, kind="svg", xmldecl=False, scale=4, light="white",
        title=f"UPI payment of {inr(bill.outstanding)} for bill {bill.number}", svgns=False,
    )
    # Segno escapes the title and converts the payment URI into QR modules.
    return mark_safe(output.getvalue().decode("utf-8"))
