import logging

from django.conf import settings
from django.core.mail import send_mail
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


def notify_document(*, farmer, template_key, document: bytes, filename: str, caption: str) -> NotificationLog:
    """Send a file to a farmer's Telegram chat and log the attempt like ``notify``. Telegram only."""
    status = NotificationLog.Status
    log = NotificationLog(farmer=farmer, template_key=template_key, text=caption, channel="TELEGRAM")
    try:
        with transaction.atomic():
            log.save(force_insert=True)
    except DatabaseError:
        logger.error("Could not record a document notification attempt")
        log.status = status.FAILED
        log.error = "The notification log is unavailable"
        return log

    sent_at = None
    error = ""
    try:
        if not farmer.telegram_chat_id:
            outcome, error = status.NO_CHANNEL, "Farmer has not linked Telegram"
        elif get_channel("telegram").send_document(farmer.telegram_chat_id, document, filename, caption):
            outcome, sent_at = status.SENT, timezone.now()
        else:
            outcome, error = status.FAILED, "The messaging provider rejected the document"
    except ChannelNotConfigured as exc:
        outcome, error = status.NO_CHANNEL, str(exc)
    except Exception:
        outcome, error = status.FAILED, "The messaging provider could not send the document"

    for secret in (settings.TELEGRAM_BOT_TOKEN,):
        if secret:
            error = error.replace(secret, "[redacted]")
    log.status, log.error, log.sent_at = outcome, error[:200], sent_at
    try:
        with transaction.atomic():
            log.save(update_fields=["status", "error", "sent_at"])
    except DatabaseError:
        logger.error("Could not update the document notification outcome")
    return log


def already_sent(template_key) -> bool:
    return NotificationLog.objects.filter(template_key=template_key, status=NotificationLog.Status.SENT).exists()


def notify_staff(*, template_key, text, repeat_after=None):
    """Email configured staff recipients and log unavailable or failed delivery."""
    sent = NotificationLog.objects.filter(
        farmer__isnull=True, operator__isnull=True, template_key=template_key,
        channel=NotificationLog.Channel.EMAIL, status=NotificationLog.Status.SENT,
    )
    if repeat_after is not None:
        sent = sent.filter(sent_at__gte=timezone.now() - repeat_after)
    existing = sent.first()
    if existing is not None:
        return existing

    log = NotificationLog(
        farmer=None, operator=None, template_key=template_key, text=text,
        channel=NotificationLog.Channel.EMAIL,
    )
    try:
        with transaction.atomic():
            log.save(force_insert=True)
    except DatabaseError:
        logger.error("Could not record a staff notification attempt")
        log.status = NotificationLog.Status.FAILED
        log.error = "The notification log is unavailable"
        return log

    recipients = settings.STAFF_ALERT_EMAILS
    if not recipients or not settings.EMAIL_HOST:
        outcome = NotificationLog.Status.NO_CHANNEL
        error = "Configure STAFF_ALERT_EMAILS and EMAIL_HOST for staff alert delivery"
        sent_at = None
    else:
        try:
            sent = send_mail(
                subject=f"KhetSaathi: {template_key.replace('_', ' ').capitalize()}",
                message=text,
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=recipients,
                fail_silently=False,
            )
            outcome = NotificationLog.Status.SENT if sent else NotificationLog.Status.FAILED
            error = "" if sent else "The email backend did not accept the alert"
            sent_at = timezone.now() if sent else None
        except Exception:
            logger.exception("Could not send staff notification %s", template_key)
            outcome = NotificationLog.Status.FAILED
            error = "The email provider could not send the alert"
            sent_at = None

    log.status, log.error, log.sent_at = outcome, error, sent_at
    try:
        with transaction.atomic():
            log.save(update_fields=["status", "error", "sent_at"])
    except DatabaseError:
        logger.error("Could not update the staff notification outcome")
    return log


def notify_mechanic(*, mechanic, template_key, text, reply_markup: dict | None = None) -> NotificationLog:
    """Send one Telegram message to a mechanic and log it. Mechanics always use Telegram.

    The log has no farmer or operator; the mechanic is part of the template key.
    """
    status = NotificationLog.Status
    log = NotificationLog(template_key=template_key, text=text, channel=NotificationLog.Channel.TELEGRAM)
    try:
        with transaction.atomic():
            log.save(force_insert=True)
    except DatabaseError:
        logger.error("Could not record a mechanic notification attempt")
        log.status = status.FAILED
        log.error = "The notification log is unavailable"
        return log

    sent_at = None
    error = ""
    try:
        sender = get_channel("telegram")
        options = {"reply_markup": reply_markup} if reply_markup is not None else {}
        if sender.send(mechanic.telegram_chat_id, text, **options):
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
        logger.error("Could not update the mechanic notification outcome")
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
