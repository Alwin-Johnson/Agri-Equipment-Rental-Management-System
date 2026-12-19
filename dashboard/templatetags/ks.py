from decimal import Decimal, ROUND_HALF_UP

from django import template
from django.utils.timezone import template_localtime

register = template.Library()


@register.filter
def inr(value, minus_sign="-"):
    amount = Decimal(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    whole, fraction = f"{abs(amount):.2f}".split(".")
    groups = [whole[-3:]]
    whole = whole[:-3]
    while whole:
        groups.append(whole[-2:])
        whole = whole[:-2]
    sign = minus_sign if amount < 0 else ""
    cents = f".{fraction}" if fraction != "00" else ""
    return f"{sign}₹{','.join(reversed(groups))}{cents}"


@register.filter
def compact_time_range(slot):
    def local(endpoint):
        return template_localtime(endpoint) if endpoint is not None else None

    def clock(value):
        return value.strftime("%I:%M %p").lstrip("0")

    start, end = local(slot.lower), local(slot.upper)
    if start is None:
        return f"Until {clock(end)}" if end else "Any time"
    if end is None:
        return f"From {clock(start)}"
    if start.date() != end.date():
        return f"{start.day} {start:%b}, {clock(start)} – {end.day} {end:%b}, {clock(end)}"
    start_label = clock(start)
    if start.strftime("%p") == end.strftime("%p"):
        start_label = start_label.rsplit(" ", 1)[0]
    return f"{start_label} – {clock(end)}"


@register.simple_tag
def form_input(field):
    attrs = {"aria-required": "true"} if field.field.required else None
    widget = field.as_widget(attrs=attrs)
    if field.field.show_hidden_initial:
        widget += field.as_hidden(only_initial=True)
    return widget
