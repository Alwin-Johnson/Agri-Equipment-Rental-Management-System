"""Locate and link Telegram chats to existing Farmer/Operator records.

No new models or fields: linking only fills the existing
``telegram_chat_id`` on records created by staff in the admin.
"""

import re

from asgiref.sync import sync_to_async
from django.db import connection, transaction
from django.db.models import F, Func, Value

from core.models import Farmer, Operator

LINKED = "linked"
ALREADY_LINKED = "already_linked"
NOT_FOUND = "not_found"
AMBIGUOUS = "ambiguous"
IN_USE = "in_use"


def normalize_phone(raw: str) -> str:
    """Strip formatting and a recognised prefix from an Indian mobile."""
    digits = re.sub(r"[^0-9]", "", raw)
    match = re.fullmatch(r"(?:0091|91|0)?([6-9][0-9]{9})", digits)
    return match[1] if match else digits


def _get_linked_account(chat_id: int) -> tuple[str, Farmer | Operator] | None:
    farmer = Farmer.objects.filter(telegram_chat_id=chat_id).first()
    if farmer is not None:
        return ("farmer", farmer)
    operator = Operator.objects.filter(telegram_chat_id=chat_id, is_active=True).first()
    if operator is not None:
        return ("operator", operator)
    return None


def _link_by_phone(chat_id: int, raw_phone: str) -> tuple[str, Farmer | Operator | None]:
    phone = normalize_phone(raw_phone)
    with transaction.atomic():
        # Row locks cannot protect an unlinked chat across the two tables.
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [chat_id])
        existing = (
            Farmer.objects.select_for_update().filter(telegram_chat_id=chat_id).first()
            or Operator.objects.select_for_update().filter(telegram_chat_id=chat_id).first()
        )
        if existing is not None:
            if isinstance(existing, Operator) and not existing.is_active:
                return (IN_USE, None)
            return (ALREADY_LINKED, existing)

        if not re.fullmatch(r"[6-9][0-9]{9}", phone):
            return (NOT_FOUND, None)

        # Staff forms normalise new farmer numbers. Admin and older records can
        # retain prefixes and separators, so compare digits for both models.
        digits = Func(F("phone"), Value("[^0-9]"), Value(""), Value("g"), function="regexp_replace")
        variants = (phone, f"0{phone}", f"91{phone}", f"0091{phone}")
        farmers = Farmer.objects.alias(phone_digits=digits).filter(phone_digits__in=variants)
        operators = Operator.objects.alias(phone_digits=digits).filter(
            phone_digits__in=variants, is_active=True,
        )
        matches = list(farmers.select_for_update().order_by("pk")[:2])
        matches.extend(operators.select_for_update().order_by("pk")[:2])
        if len(matches) > 1:
            return (AMBIGUOUS, None)
        if not matches:
            return (NOT_FOUND, None)
        record = matches[0]
        if record.telegram_chat_id not in (None, chat_id):
            # Account belongs to another chat; staff must resolve it.
            return (IN_USE, None)
        record.telegram_chat_id = chat_id
        record.save(update_fields=["telegram_chat_id"])
        return (LINKED, record)


async def get_linked_account(chat_id: int) -> tuple[str, Farmer | Operator] | None:
    return await sync_to_async(_get_linked_account, thread_sensitive=True)(chat_id)


async def link_by_phone(chat_id: int, phone: str) -> tuple[str, Farmer | Operator | None]:
    return await sync_to_async(_link_by_phone, thread_sensitive=True)(chat_id, phone)


def _set_farmer_language(farmer_id: int, language: str) -> None:
    Farmer.objects.filter(pk=farmer_id).update(preferred_language=language)


async def set_farmer_language(farmer_id: int, language: str) -> None:
    """Persist an explicitly chosen language to Farmer.preferred_language."""
    await sync_to_async(_set_farmer_language, thread_sensitive=True)(farmer_id, language)
