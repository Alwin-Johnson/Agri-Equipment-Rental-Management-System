"""Parse typed numbers and dates from Telegram messages."""

import re
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

_DEVANAGARI_DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")


def normalize_digits(raw: str | None) -> str:
    """Trim input and translate Devanagari digits to ASCII."""
    return (raw or "").strip().translate(_DEVANAGARI_DIGITS)


def parse_meter_reading(raw: str | None) -> Decimal | None:
    """Parse a non-negative reading with ASCII or Devanagari digits."""
    if not raw:
        return None
    normalized = normalize_digits(raw).replace(",", ".")
    if not re.fullmatch(r"\d+(?:\.\d+)?", normalized):
        return None
    try:
        value = Decimal(normalized)
        if not value.is_finite() or value < 0:
            return None
        return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return None


def parse_area_number(raw: str | None) -> Decimal | None:
    """A field area must be positive after rounding to two decimal places."""
    value = parse_meter_reading(raw)
    return value if value is not None and value > 0 else None


def parse_positive_decimal(raw: str | None) -> Decimal | None:
    """A strictly positive quantity (litres, amounts typed by operators)."""
    return parse_area_number(raw)


def parse_nonnegative_decimal(raw: str | None) -> Decimal | None:
    """A zero-or-positive amount (costs, damage deductions)."""
    return parse_meter_reading(raw)


def parse_stoppage_minutes(raw: str | None) -> int | None:
    """Non-billable stoppage in whole minutes, 0..1440, with Devanagari digits."""
    if not raw:
        return None
    normalized = normalize_digits(raw)
    if not re.fullmatch(r"\d{1,4}", normalized):
        return None
    minutes = int(normalized)
    return minutes if 0 <= minutes <= 1440 else None


def parse_custom_date(raw: str | None, today: date) -> date | None:
    """Parse day/month with an optional year, otherwise use the next occurrence."""
    if not raw:
        return None
    normalized = normalize_digits(raw)
    match = re.fullmatch(r"(\d{1,2})\s*[-/]\s*(\d{1,2})(?:\s*[-/]\s*(\d{2}|\d{4}))?", normalized)
    if not match:
        return None
    day, month = int(match[1]), int(match[2])
    try:
        if match[3]:
            year = int(match[3])
            if len(match[3]) == 2:
                year += 2000
            return date(year, month, day)
        candidate = date(today.year, month, day)
        return candidate if candidate >= today else date(today.year + 1, month, day)
    except ValueError:
        return None
