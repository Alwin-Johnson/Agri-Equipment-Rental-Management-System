"""Public farmer landing page, served at `/` to anonymous visitors."""

import re

from django.conf import settings
from django.shortcuts import render

from core.models import MachineType

UNIT_LABELS = {
    MachineType.BillingUnit.HOUR: ("घंटा", "hour"),
    MachineType.BillingUnit.ACRE: ("एकड़", "acre"),
    MachineType.BillingUnit.DAY: ("दिन", "day"),
}


def rate_icon(name):
    name = name.lower()
    for key, icon in (("tractor", "tractor"), ("seed", "seed"), ("drill", "seed"),
                      ("combine", "combine"), ("reaper", "combine"), ("spray", "tool")):
        if key in name:
            return icon
    return "tool"


def farmer_landing(request):
    phone = settings.BUSINESS_PHONE
    bot = settings.TELEGRAM_BOT_USERNAME
    rates = [
        {
            "name": machine_type.name,
            "icon": rate_icon(machine_type.name),
            "rate": machine_type.rate,
            "unit_hi": UNIT_LABELS[machine_type.billing_unit][0],
            "unit_en": UNIT_LABELS[machine_type.billing_unit][1],
        }
        for machine_type in MachineType.objects.order_by("name", "pk")
        if machine_type.billing_unit in UNIT_LABELS
    ]
    return render(request, "landing.html", {
        "business_name": settings.BUSINESS_NAME or "KhetSaathi",
        "business_address": settings.BUSINESS_ADDRESS,
        "business_phone": phone,
        "call_href": "tel:" + re.sub(r"[^\d+]", "", phone) if phone else "",
        "telegram_url": f"https://t.me/{bot}" if bot else "",
        "rates": rates,
    })
