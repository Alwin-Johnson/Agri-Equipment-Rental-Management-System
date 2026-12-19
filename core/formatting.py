from decimal import Decimal


def format_decimal(value: Decimal) -> str:
    """Display an area or meter reading without unnecessary decimal zeroes."""
    return f"{Decimal(value):.2f}".rstrip("0").rstrip(".") or "0"
