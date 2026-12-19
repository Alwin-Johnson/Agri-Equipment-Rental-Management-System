from .models import NotificationLog


HANDOFF_PREFIX = "whatsapp_handoff:"


def is_whatsapp_handoff(log):
    return log.channel == NotificationLog.Channel.WHATSAPP and (
        log.template_key == "bill_reminder" or log.template_key.startswith(HANDOFF_PREFIX)
    )


def notification_status(log):
    if log.status == NotificationLog.Status.SENT:
        label = "Opened in WhatsApp" if is_whatsapp_handoff(log) else "Sent"
        return label, "leaf"
    if log.status == NotificationLog.Status.NO_CHANNEL:
        return "Not reachable", "haldi"
    if log.status == NotificationLog.Status.FAILED:
        return "Failed", "brick"
    return log.get_status_display(), ""
