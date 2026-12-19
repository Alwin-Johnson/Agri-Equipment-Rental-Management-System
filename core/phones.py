"""Normalization and lookup for Indian mobile numbers."""

import re

from django.db.models import F, Func, Value


def normalize_indian_phone(raw: str | None) -> str | None:
    digits = re.sub(r"[\s().-]", "", raw or "")
    match = re.fullmatch(r"(?:\+91|0091|91|0)?([6-9][0-9]{9})", digits)
    return match[1] if match else None


def matching_mobile_numbers(queryset, phone: str):
    """Match canonical numbers and legacy records with prefixes and separators."""
    digits = Func(F("phone"), Value("[^0-9]"), Value(""), Value("g"), function="regexp_replace")
    variants = (phone, f"0{phone}", f"91{phone}", f"0091{phone}")
    return queryset.alias(phone_digits=digits).filter(phone_digits__in=variants)
