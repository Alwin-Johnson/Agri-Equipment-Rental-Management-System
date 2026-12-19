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


@register.filter
def clock_range(slot):
    """24-hour range like 07:00–10:00, the format the schedule uses."""
    start, end = (template_localtime(value) if value is not None else None for value in (slot.lower, slot.upper))
    if start is None and end is None:
        return "Any time"
    if start is None:
        return f"Until {end:%H:%M}"
    if end is None:
        return f"From {start:%H:%M}"
    if start == end:
        return f"{start:%H:%M}"
    if start.date() != end.date():
        return f"{start:%H:%M} – {end.day} {end:%b} {end:%H:%M}"
    return f"{start:%H:%M}–{end:%H:%M}"


@register.simple_tag
def form_input(field):
    attrs = {"aria-required": "true"} if field.field.required else None
    widget = field.as_widget(attrs=attrs)
    if field.field.show_hidden_initial:
        widget += field.as_hidden(only_initial=True)
    return widget


@register.filter
def date_range(booking):
    """Short preferred dates: "19 Dec", "19–21 Dec" or "30 Dec – 2 Jan"."""
    first, last = booking.preferred_from, booking.preferred_to
    if not first or not last:
        return ""
    if first == last:
        return f"{first.day} {first:%b}"
    if (first.year, first.month) == (last.year, last.month):
        return f"{first.day}–{last.day} {last:%b}"
    return f"{first.day} {first:%b} – {last.day} {last:%b}"


@register.filter
def pct(value):
    """A percentage, or a dash when it could not be worked out."""
    return "—" if value is None else f"{Decimal(value).normalize():f}%"


@register.filter
def num(value):
    """A plain number without trailing zeros, or a dash when it could not be worked out."""
    return "—" if value is None else f"{Decimal(value).normalize():f}"
