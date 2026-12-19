from django import template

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
