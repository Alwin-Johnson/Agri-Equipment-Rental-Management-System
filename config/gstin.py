"""GSTIN shape check for the optional BUSINESS_GSTIN setting."""

import re

from django.core.exceptions import ImproperlyConfigured

# 2-digit state code, 10-character PAN, entity number, the letter Z, check character.
GSTIN_RE = re.compile(r"^\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")


def clean_gstin(value: str) -> str:
    """Uppercase and strip; empty stays empty; a malformed value raises ImproperlyConfigured."""
    value = (value or "").strip().upper()
    if value and not GSTIN_RE.match(value):
        raise ImproperlyConfigured("BUSINESS_GSTIN must be a 15-character GSTIN, for example 22AAAAA0000A1Z5 shape")
    return value
