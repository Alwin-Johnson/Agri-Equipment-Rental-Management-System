import logging

from django.conf import settings
from django.db import DatabaseError, transaction
from django.db.models import Q
from django.utils import timezone

from .channels import ChannelNotConfigured, get_channel
from .messages import normalize_phone
from .models import NotificationLog


logger = logging.getLogger(__name__)


def notify(
    *, farmer, template_key, text, channel=None, reply_markup: dict | None = None
) -> NotificationLog:
    name = channel or settings.NOTIFY_CHANNEL
    status = NotificationLog.Status
    log = NotificationLog(farmer=farmer, template_key=template_key, text=text, channel=name.upper())
    try:
        with transaction.atomic():
            log.save(force_insert=True)
    except DatabaseError:
        logger.error("Could not record a notification attempt")
        log.status = status.FAILED
        log.error = "The notification log is unavailable"
        return log

    sent_at = None
    error = ""
    try:
        sender = get_channel(name)
        if name == "telegram":
            recipient = farmer.telegram_chat_id
            missing_recipient = "Farmer has not linked Telegram"
        else:
            recipient = normalize_phone(farmer.phone)
            missing_recipient = "Farmer has no valid Indian mobile number"
        if not recipient:
            outcome, error = status.NO_CHANNEL, missing_recipient
        else:
            options = {}
            if name == "telegram":
                if reply_markup is not None:
                    options["reply_markup"] = reply_markup
            else:
                templates = settings.WHATSAPP_TEMPLATES
                template = templates.get(template_key) or templates.get(template_key.partition(":")[0])
                if template:
                    options = {"template_name": template, "body_parameters": (text,)}
            if sender.send(recipient, text, **options):
                outcome, sent_at = status.SENT, timezone.now()
            else:
                outcome, error = status.FAILED, "The messaging provider rejected the message"
    except ChannelNotConfigured as exc:
        outcome, error = status.NO_CHANNEL, str(exc)
    except Exception:
        outcome, error = status.FAILED, "The messaging provider could not send the message"

    for secret in (settings.TELEGRAM_BOT_TOKEN, settings.WHATSAPP_TOKEN):
        if secret:
            error = error.replace(secret, "[redacted]")
    log.status, log.error, log.sent_at = outcome, error[:200], sent_at
    try:
        with transaction.atomic():
            log.save(update_fields=["status", "error", "sent_at"])
    except DatabaseError:
        logger.error("Could not update the notification outcome")
    return log


def recently_notified(farmer, template_key, within):
    return NotificationLog.objects.filter(
        farmer=farmer, template_key=template_key, created_at__gte=timezone.now() - within,
    ).exists()


def bill_handoff(bill):
    # Manual WhatsApp handoffs use the original key and include the exact bill number.
    return Q(
        template_key="bill_reminder", channel=NotificationLog.Channel.WHATSAPP,
        text__contains=f"बिल {bill.number} के ₹",
    )


def message_label(template_key):
    return template_key.partition(":")[0].replace("_", " ").capitalize()
