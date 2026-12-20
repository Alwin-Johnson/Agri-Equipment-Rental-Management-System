"""Locate and link Telegram chats to existing Farmer/Operator records.

No new models or fields: linking only fills the existing
``telegram_chat_id`` on records created by staff in the admin.
"""

import re

from asgiref.sync import sync_to_async
from django.db import IntegrityError, connection, transaction
from core.models import Farmer, Mechanic, Operator
from core.phones import matching_mobile_numbers, normalize_indian_phone

LINKED = "linked"
ALREADY_LINKED = "already_linked"
NOT_FOUND = "not_found"
AMBIGUOUS = "ambiguous"
IN_USE = "in_use"


def normalize_phone(raw: str) -> str:
    """Strip formatting and a recognised prefix from an Indian mobile."""
    return normalize_indian_phone(raw) or re.sub(r"[^0-9]", "", raw)


def _get_linked_account(chat_id: int) -> tuple[str, Farmer | Operator] | None:
    farmer = Farmer.objects.filter(telegram_chat_id=chat_id).first()
    if farmer is not None:
        return ("farmer", farmer)
    operator = Operator.objects.filter(telegram_chat_id=chat_id, is_active=True).first()
    if operator is not None:
        return ("operator", operator)
    return None


def _link_by_phone(chat_id: int, raw_phone: str) -> tuple[str, Farmer | Operator | None]:
    phone = normalize_indian_phone(raw_phone)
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

        if phone is None:
            return (NOT_FOUND, None)

        # Staff forms normalise new farmer numbers. Admin and older records can
        # retain prefixes and separators, so compare digits for both models.
        farmers = matching_mobile_numbers(Farmer.objects.all(), phone)
        operators = matching_mobile_numbers(Operator.objects.filter(is_active=True), phone)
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


def _link_mechanic_by_phone(chat_id: int, raw_phone: str) -> tuple[str, Mechanic | None]:
    """Link a chat to an active Mechanic with this phone. Runs alongside the farmer/operator link.

    A mechanic's number may also be a farmer's or operator's, so this never changes that link.
    """
    phone = normalize_indian_phone(raw_phone)
    if phone is None:
        return (NOT_FOUND, None)
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [chat_id])
        holder = Mechanic.objects.select_for_update().filter(telegram_chat_id=chat_id).first()
        if holder is not None:
            return (ALREADY_LINKED, holder) if holder.is_active else (IN_USE, None)
        matches = list(
            matching_mobile_numbers(Mechanic.objects.filter(is_active=True), phone)
            .select_for_update().order_by("pk")[:2]
        )
        if len(matches) > 1:
            return (AMBIGUOUS, None)
        if not matches:
            return (NOT_FOUND, None)
        record = matches[0]
        if record.telegram_chat_id not in (None, chat_id):
            return (IN_USE, None)
        record.telegram_chat_id = chat_id
        record.save(update_fields=["telegram_chat_id", "updated_at"])
        return (LINKED, record)


async def link_mechanic_by_phone(chat_id: int, phone: str) -> tuple[str, Mechanic | None]:
    return await sync_to_async(_link_mechanic_by_phone, thread_sensitive=True)(chat_id, phone)


def _register_farmer(chat_id: int, raw_phone: str, name: str, village_id: int, language: str) -> tuple[str, Farmer | Operator | None]:
    """Create a farmer for a verified phone that has no account, and link this chat to it.

    If the office added the number (or another chat linked) in the meantime, link to that record instead.
    """
    outcome, record = _link_by_phone(chat_id, raw_phone)
    if outcome != NOT_FOUND:
        return outcome, record
    try:
        with transaction.atomic():
            farmer = Farmer.objects.create(
                name=name, phone=normalize_indian_phone(raw_phone), village_id=village_id,
                telegram_chat_id=chat_id, preferred_language=language,
            )
    except IntegrityError:
        return _link_by_phone(chat_id, raw_phone)
    return LINKED, farmer


async def register_farmer(chat_id: int, raw_phone: str, name: str, village_id: int, language: str) -> tuple[str, Farmer | Operator | None]:
    return await sync_to_async(_register_farmer, thread_sensitive=True)(chat_id, raw_phone, name, village_id, language)


async def get_linked_account(chat_id: int) -> tuple[str, Farmer | Operator] | None:
    return await sync_to_async(_get_linked_account, thread_sensitive=True)(chat_id)


async def link_by_phone(chat_id: int, phone: str) -> tuple[str, Farmer | Operator | None]:
    return await sync_to_async(_link_by_phone, thread_sensitive=True)(chat_id, phone)


def _set_farmer_language(farmer_id: int, language: str) -> None:
    Farmer.objects.filter(pk=farmer_id).update(preferred_language=language)


async def set_farmer_language(farmer_id: int, language: str) -> None:
    """Persist an explicitly chosen language to Farmer.preferred_language."""
    await sync_to_async(_set_farmer_language, thread_sensitive=True)(farmer_id, language)
