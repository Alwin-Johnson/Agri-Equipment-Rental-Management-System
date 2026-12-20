"""Send an issued bill to the farmer: the PDF on Telegram, or a text summary when that is not possible.

Rendering takes about a second, so ``deliver_bill_async`` runs in a daemon thread after the transaction commits.
Nothing here may raise into the job, bill or tool request that issued the bill.
"""

import logging
import threading

from django.conf import settings
from django.db import connection

from notifications.farmer_updates import bill_caption, bill_summary
from notifications.models import NotificationLog
from notifications.service import already_sent, notify, notify_document

logger = logging.getLogger(__name__)

# Tests set this to True so delivery finishes before the request returns. Production leaves it False.
RUN_SYNC = False


def deliver_bill_async(bill_id: int) -> None:
    """Start delivery in a background thread (or inline when ``RUN_SYNC`` is set)."""
    if RUN_SYNC:
        _deliver_safely(bill_id)
        return
    threading.Thread(target=_thread_main, args=(bill_id,), daemon=True, name=f"bill-delivery-{bill_id}").start()


def _thread_main(bill_id: int) -> None:
    try:
        _deliver_safely(bill_id)
    finally:
        # A thread gets its own database connection; close it so it is not left open.
        connection.close()


def _deliver_safely(bill_id: int) -> None:
    try:
        deliver_bill(bill_id)
    except Exception:
        logger.exception("Could not deliver bill %s to the farmer", bill_id)


def deliver_bill(bill_id: int) -> str:
    """Send the bill once. Returns how it was sent: "pdf", "text" or "skipped"."""
    from .models import Bill
    from .pdf import bill_pdf

    bill = Bill.objects.select_related("farmer").get(pk=bill_id)
    pdf_key = f"bill_pdf:{bill.pk}"
    summary_key = f"bill_summary:{bill.pk}"
    if already_sent(pdf_key) or already_sent(summary_key):
        return "skipped"

    upi = settings.UPI_VPA
    farmer = bill.farmer
    if settings.NOTIFY_CHANNEL == "telegram" and farmer.telegram_chat_id:
        try:
            document = bill_pdf(bill)
        except Exception:
            # WeasyPrint or Pango missing, or a rendering error: the text summary below still reaches the farmer.
            logger.exception("Could not render bill %s as PDF", bill.number)
            document = None
        if document is not None:
            log = notify_document(
                farmer=farmer, template_key=pdf_key, document=document,
                filename=f"{bill.number}.pdf", caption=bill_caption(bill, upi),
            )
            if log.status == NotificationLog.Status.SENT:
                return "pdf"

    notify(farmer=farmer, template_key=summary_key, text=bill_summary(bill, upi))
    return "text"


def schedule_bill_delivery(bill) -> None:
    """Call inside the transaction that issues the bill; delivery starts after it commits."""
    from django.db import transaction

    bill_id = bill.pk
    transaction.on_commit(lambda: deliver_bill_async(bill_id))
