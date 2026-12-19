"""Spare-parts stock: restocking and deducting parts used on a service or breakdown."""

from collections import OrderedDict

from django.core.exceptions import ValidationError
from django.db import transaction

from .models import SparePart, SparePartUsage


def add_spare_stock(part: SparePart, quantity: int) -> SparePart:
    """Add stock to a part. The row is locked so concurrent restocks and usages do not overwrite each other."""
    if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 1:
        raise ValidationError("Enter a whole number of at least 1.")
    with transaction.atomic():
        locked = SparePart.objects.select_for_update().get(pk=part.pk)
        locked.stock_qty += quantity
        locked.save(update_fields=["stock_qty"])
    return locked


def use_spare_parts(*, machine, usage, service_log=None, breakdown=None) -> list[SparePartUsage]:
    """Deduct parts for one service log or one breakdown and record each use.

    `usage` is a list of (SparePart, quantity). Either every line is applied or none is:
    shortfalls are checked on locked rows before anything is written. Call inside a transaction
    so a later failure in the caller also rolls the deduction back.
    """
    lines = OrderedDict()
    for part, quantity in usage:
        if quantity:
            lines[part.pk] = lines.get(part.pk, 0) + quantity
    if not lines:
        return []
    if (service_log is None) == (breakdown is None):
        raise ValueError("Spare parts must be linked to exactly one service log or one breakdown.")
    if breakdown is not None and breakdown.machine_id != machine.pk:
        raise ValidationError("The breakdown must belong to this machine.")
    if service_log is not None and service_log.machine_id != machine.pk:
        raise ValidationError("The service must belong to this machine.")

    locked = {
        part.pk: part
        for part in SparePart.objects.select_for_update().filter(pk__in=lines).order_by("pk")
    }
    shortfalls = [
        f"{locked[pk].name}: {quantity} needed, {locked[pk].stock_qty} in stock"
        for pk, quantity in lines.items() if quantity > locked[pk].stock_qty
    ]
    if shortfalls:
        raise ValidationError("Not enough spare parts. " + "; ".join(shortfalls) + ".")

    created = []
    for pk, quantity in lines.items():
        part = locked[pk]
        part.stock_qty -= quantity
        part.save(update_fields=["stock_qty"])
        created.append(SparePartUsage.objects.create(
            spare_part=part, machine=machine, quantity=quantity,
            service_log=service_log, breakdown=breakdown,
        ))
    return created
