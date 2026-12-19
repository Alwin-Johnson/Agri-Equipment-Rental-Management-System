"""Interpret a Telegram voice booking against the live booking catalog."""

import re
from datetime import date, timedelta

from asgiref.sync import sync_to_async
from ai.ai import voice_to_booking
from bookings.models import Booking
from bookings.services import booking_today
from bot.services.booking_data import active_machine_types, area_exceeds_limit
from bot.services.parsing import parse_area_number
from core.models import Farmer, MachineType, TelegramBookingLimits, Village
from core.voice_aliases import split_aliases


_DEVA_CONSONANTS = {
    "क": "k", "ख": "kh", "ग": "g", "घ": "gh", "ङ": "n",
    "च": "ch", "छ": "chh", "ज": "j", "झ": "jh", "ञ": "n",
    "ट": "t", "ठ": "th", "ड": "d", "ढ": "dh", "ण": "n",
    "त": "t", "थ": "th", "द": "d", "ध": "dh", "न": "n",
    "प": "p", "फ": "ph", "ब": "b", "भ": "bh", "म": "m",
    "य": "y", "र": "r", "ल": "l", "व": "v", "श": "sh",
    "ष": "sh", "स": "s", "ह": "h", "ड़": "d", "ढ़": "dh",
}


_DEVA_VOWELS = {
    "अ": "a", "आ": "a", "इ": "i", "ई": "i", "उ": "u", "ऊ": "u",
    "ए": "e", "ऐ": "ai", "ओ": "o", "औ": "au",
    "ा": "a", "ि": "i", "ी": "i", "ु": "u", "ू": "u",
    "े": "e", "ै": "ai", "ो": "o", "ौ": "au", "ं": "n", "ँ": "n", "्": "",
}


def _transliterate_hindi(text: str) -> str:
    out = []
    for ch in text.strip().lower():
        if ch in _DEVA_CONSONANTS:
            out.append(_DEVA_CONSONANTS[ch])
        elif ch in _DEVA_VOWELS:
            out.append(_DEVA_VOWELS[ch])
        elif ch.isalnum() or ch.isspace():
            out.append(ch)
    return re.sub(r"\s+", " ", "".join(out)).strip()


def _match_machine_type(raw: str | None, active_types: list[MachineType]) -> MachineType | None:
    if not raw:
        return None
    needle = raw.strip().lower()
    if not needle:
        return None

    for mt in active_types:
        if mt.code.lower() == needle or mt.name.lower() == needle:
            return mt

    exact_aliases = [mt for mt in active_types if needle in {alias.lower() for alias in split_aliases(mt.voice_aliases)}]
    if exact_aliases:
        return exact_aliases[0] if len(exact_aliases) == 1 else None

    for mt in active_types:
        if needle in mt.code.lower() or needle in mt.name.lower() or mt.code.lower() in needle:
            return mt

    matches = [
        mt for mt in active_types
        if any(alias.lower() in needle for alias in split_aliases(mt.voice_aliases))
    ]
    return matches[0] if len(matches) == 1 else None


def _match_village(raw: str | None, farmer: Farmer) -> Village | None:
    if not raw:
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None

    lowered = cleaned.lower()
    translit = _transliterate_hindi(cleaned)
    candidates = [c for c in (lowered, translit) if c]

    # Search farmer's district first, then other districts.
    farmer_district_id = farmer.village.district_id if farmer.village_id else None
    all_villages = list(Village.objects.select_related("district").order_by("name", "pk"))
    ordered = sorted(
        all_villages,
        key=lambda v: (v.district_id != farmer_district_id, v.name, v.pk),
    )

    for cand in candidates:
        for village in ordered:
            if village.name.lower() == cand:
                return village

    for village in ordered:
        if lowered in {alias.lower() for alias in split_aliases(village.voice_aliases)}:
            return village

    for cand in candidates:
        if len(cand) < 3:
            continue
        for village in ordered:
            v_lower = village.name.lower()
            if cand in v_lower or v_lower in cand:
                return village

    # Consonant-skeleton fallback for minor Hindi transliteration differences (e.g. सिमरोल -> smrl).
    if translit and len(translit) >= 3:
        sk_needle = re.sub(r"[aeiou\s]+", "", translit)
        if len(sk_needle) >= 3:
            for village in ordered:
                sk_village = re.sub(r"[aeiou\s]+", "", village.name.lower())
                if sk_village and (sk_needle in sk_village or sk_village in sk_needle):
                    return village
    return None


def _parse_voice_unit(raw: str | None) -> str | None:
    if not raw:
        return None
    text = raw.strip().upper()
    if text in Booking.AreaUnit.values:
        return text
    lower = raw.strip().lower()
    if any(tok in lower for tok in ("bigha", "बीघ", "बीग", "भीख")):
        return Booking.AreaUnit.BIGHA
    if any(tok in lower for tok in ("acre", "एकड़", "एकर", "एकड", "हेकड")):
        return Booking.AreaUnit.ACRE
    return None


def _parse_voice_date(raw) -> date | None:
    if isinstance(raw, date):
        return raw
    if isinstance(raw, str):
        try:
            return date.fromisoformat(raw.strip())
        except ValueError:
            return None
    return None


def _match_voice_draft_sync(farmer_id: int, ai_draft: dict) -> tuple[dict, bool]:
    """Match voice_to_booking output against real database records."""
    farmer = Farmer.objects.select_related("village__district").get(pk=farmer_id)
    active_types = active_machine_types()
    today = booking_today()
    limits = TelegramBookingLimits.current()

    draft: dict = {
        "farmer_id": farmer.pk,
        "raw_message": (ai_draft.get("raw_message") or "").strip(),
    }

    mt = _match_machine_type(ai_draft.get("machine_type_code"), active_types)
    if mt is not None:
        draft["machine_type_id"] = mt.pk

    village = _match_village(ai_draft.get("village_name"), farmer)
    if village is not None:
        draft["village_id"] = village.pk

    unit = _parse_voice_unit(ai_draft.get("area_unit"))
    if unit is not None:
        draft["area_unit"] = unit

    raw_area = ai_draft.get("area_value")
    area = parse_area_number(str(raw_area)) if raw_area is not None else None
    if area is not None:
        if village is not None and unit is not None:
            if not area_exceeds_limit(village.pk, area, unit, limits.max_area_acres):
                draft["area_value"] = str(area)
        elif unit == Booking.AreaUnit.ACRE:
            if area <= limits.max_area_acres:
                draft["area_value"] = str(area)
        else:
            draft["area_value"] = str(area)

    p_from = _parse_voice_date(ai_draft.get("preferred_from"))
    p_to = _parse_voice_date(ai_draft.get("preferred_to")) or p_from
    if (
        p_from is not None
        and p_to is not None
        and today <= p_from <= today + timedelta(days=limits.max_advance_days)
        and p_from <= p_to
        and (p_to - p_from).days <= limits.max_range_days
    ):
        draft["preferred_from"] = p_from.isoformat()
        draft["preferred_to"] = p_to.isoformat()

    matched_keys = ("machine_type_id", "village_id", "area_unit", "area_value", "preferred_from")
    has_match = any(k in draft for k in matched_keys)
    if has_match:
        draft["from_voice"] = True
        draft["source"] = Booking.Source.TELEGRAM_VOICE
    return draft, has_match


async def voice_booking_draft(voice, farmer_id: int) -> tuple[dict, bool]:
    """Download and interpret the note, returning a draft for the conversation."""
    try:
        tg_file = await voice.get_file()
        audio_bytes = bytes(await tg_file.download_as_bytearray())
        ai_draft = await sync_to_async(voice_to_booking, thread_sensitive=True)(audio_bytes)
        return await sync_to_async(_match_voice_draft_sync, thread_sensitive=True)(farmer_id, ai_draft)
    except Exception:
        return {"farmer_id": farmer_id}, False
