from decimal import Decimal, ROUND_HALF_UP

from core.models import MachineType


def estimate_price(machine_type, acres=None, preferred_from=None, preferred_to=None, group=None):
    if machine_type is None:
        return None
    unit = machine_type.billing_unit
    has_group_rate = group is not None and group.agreed_rate is not None
    rate = group.agreed_rate if has_group_rate else machine_type.rate
    quantity = None
    if unit == MachineType.BillingUnit.ACRE:
        quantity = acres
    elif unit == MachineType.BillingUnit.DAY and preferred_from and preferred_to and preferred_from <= preferred_to:
        quantity = (preferred_to - preferred_from).days + 1
    return {
        "unit": unit, "rate": rate, "quantity": quantity, "group": group if has_group_rate else None,
        "total": (rate * quantity).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) if quantity is not None else None,
    }
