"""Locate and link Telegram chats to existing Farmer/Operator records.

No new models or fields: linking only fills the existing
``telegram_chat_id`` on records created by staff in the admin.
"""

from asgiref.sync import sync_to_async
from django.db import transaction

from core.models import Farmer, Operator

LINKED = "linked"
ALREADY_LINKED = "already_linked"
NOT_FOUND = "not_found"
AMBIGUOUS = "ambiguous"
IN_USE = "in_use"


def normalize_phone(raw: str) -> str:
    """Reduce a Telegram contact number to the stored 10-digit local form.

    Telegram returns international numbers ("+919876543210" or
    "919876543210"); records store plain 10-digit Indian mobiles
    (see tests/conftest.py).
    """
    digits = "".join(character for character in raw if character.isdigit())
    if digits.startswith("0091"):
        digits = digits[4:]
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    if len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    return digits


def _get_linked_account(chat_id: int) -> tuple[str, Farmer | Operator] | None:
    farmer = Farmer.objects.filter(telegram_chat_id=chat_id).first()
    if farmer is not None:
        return ("farmer", farmer)
    operator = Operator.objects.filter(telegram_chat_id=chat_id).first()
    if operator is not None:
        return ("operator", operator)
    return None


def _link_by_phone(chat_id: int, phone: str) -> tuple[str, Farmer | Operator | None]:
    with transaction.atomic():
        existing = (
            Farmer.objects.select_for_update().filter(telegram_chat_id=chat_id).first()
            or Operator.objects.select_for_update().filter(telegram_chat_id=chat_id).first()
        )
        if existing is not None:
            # Already linked: never relink a chat to a different account.
            return (ALREADY_LINKED, existing)

        farmer = Farmer.objects.select_for_update().filter(phone=phone).first()
        operator = (
            Operator.objects.select_for_update()
            .filter(phone=phone, is_active=True)
            .first()
        )
        if farmer is not None and operator is not None:
            return (AMBIGUOUS, None)
        record = farmer or operator
        if record is None:
            return (NOT_FOUND, None)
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
