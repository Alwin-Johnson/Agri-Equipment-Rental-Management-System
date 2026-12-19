from datetime import timedelta

from django import template
from django.template.defaultfilters import date
from django.utils import timezone

from notifications.presentation import notification_status

from notifications.messages import booking_message, farmer_greeting, normalize_phone, whatsapp_url

register = template.Library()
register.filter("valid_contact_phone", normalize_phone)


@register.inclusion_tag("includes/contact.html")
def contact_actions(farmer, booking=None, assignment=None, position=None, compact=False):
    text = booking_message(booking, assignment, position) if booking else farmer_greeting(farmer)
    return {
        "phone": normalize_phone(farmer.phone), "whatsapp": whatsapp_url(farmer.phone, text),
        "farmer": farmer, "compact": compact,
    }


register.filter("notification_status", notification_status)


@register.filter
def reminder_time(contacted_at):
    now = timezone.now()
    minutes = int((now - contacted_at).total_seconds() // 60)
    if minutes < 1:
        return "just now"
    if minutes < 60:
        return f"{minutes} minute{'s' if minutes != 1 else ''} ago"
    hours = minutes // 60
    if hours < 24:
        return f"{hours} hour{'s' if hours != 1 else ''} ago"
    if timezone.localdate(contacted_at) == timezone.localdate(now) - timedelta(days=1):
        return "yesterday"
    return date(timezone.localtime(contacted_at), "j M Y")
