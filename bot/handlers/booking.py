"""Farmer booking conversation (buttons + voice), My Bookings, and Bills handlers."""

import re
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.exceptions import ValidationError
from django.utils import timezone
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    TypeHandler,
    filters,
)

from ai.ai import AIUnavailable, voice_to_booking
from billing.models import Bill
from billing.queries import UNPAID, with_balances
from bookings.estimates import estimate_price
from bookings.models import Booking
from bookings.services import (
    booking_summary_text,
    create_booking_from_bot,
    farmer_bookings,
    farmer_cancel_booking,
)
from bookings.status import InvalidTransition
from bot.handlers.start import (
    CONTACT_REQUEST_EN,
    CONTACT_REQUEST_HI,
    MENU_PROMPT_EN,
    MENU_PROMPT_HI,
    start,
)
from bot.keyboards import (
    area_unit_keyboard,
    cancel_button,
    cancel_only_keyboard,
    confirm_booking_keyboard,
    crop_keyboard,
    farmer_menu,
    share_contact_keyboard,
    when_keyboard,
)
from bot.language import pick
from bot.services import identity
from core.models import District, Farmer, Machine, MachineType, TelegramBookingLimits, Village
from core.voice_aliases import split_aliases
from dashboard.templatetags.ks import inr

MACHINE_TYPE, VILLAGE, AREA_UNIT, AREA_VALUE, CROP, WHEN, CUSTOM_DATE, CONFIRM, VOICE = range(9)

_DEVANAGARI_DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")

CROP_PROMPT_HI = "यह काम किस फसल के लिए है?"
CROP_PROMPT_EN = "Which crop is this job for?"
CROP_ERROR_HI = "कृपया फसल का नाम दर्ज करें (अधिकतम 100 अक्षर)।"
CROP_ERROR_EN = "Please enter a crop name (up to 100 characters)."
VOICE_FALLBACK_HI = "आवाज़ समझ नहीं आई। बटन से बुक करें।"
VOICE_FALLBACK_EN = "Couldn't understand the voice note. Book with the buttons."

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


def _ist_today() -> date:
    return timezone.localdate(timezone.now(), timezone.get_default_timezone())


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


def parse_area_number(raw: str | None) -> Decimal | None:
    """Parse a positive field area from ASCII/Devanagari digits with '.' or ','."""
    if not raw:
        return None
    normalized = raw.strip().translate(_DEVANAGARI_DIGITS).replace(",", ".")
    if not re.fullmatch(r"\d+(?:\.\d+)?", normalized):
        return None
    try:
        value = Decimal(normalized)
    except InvalidOperation:
        return None
    if not value.is_finite() or value <= 0:
        return None
    quantized = value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return quantized if quantized > 0 else None


def parse_custom_date(raw: str | None, today: date) -> date | None:
    """Parse day/month with an optional year, otherwise use the next occurrence."""
    if not raw:
        return None
    normalized = raw.strip().translate(_DEVANAGARI_DIGITS)
    match = re.fullmatch(r"(\d{1,2})\s*[-/]\s*(\d{1,2})(?:\s*[-/]\s*(\d{4}))?", normalized)
    if not match:
        return None
    day, month = int(match[1]), int(match[2])
    if match[3]:
        try:
            return date(int(match[3]), month, day)
        except ValueError:
            return None
    try:
        candidate = date(today.year, month, day)
    except ValueError:
        return None
    if candidate < today:
        try:
            candidate = date(today.year + 1, month, day)
        except ValueError:
            return None
    return candidate


def _active_machine_types() -> list[MachineType]:
    active_ids = Machine.objects.exclude(status=Machine.Status.RETIRED).values("machine_type_id")
    return list(MachineType.objects.filter(pk__in=active_ids).order_by("name", "pk"))


def _is_active_machine_type(machine_type_id: int) -> MachineType | None:
    active_ids = Machine.objects.exclude(status=Machine.Status.RETIRED).values("machine_type_id")
    return MachineType.objects.filter(pk=machine_type_id, pk__in=active_ids).first()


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
    active_types = _active_machine_types()
    today = _ist_today()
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
            if not _area_exceeds_limit(village.pk, area, unit, limits.max_area_acres):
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


def _village_choices(farmer_id: int, district_id: int | None = None) -> tuple[list[Village], bool]:
    farmer = Farmer.objects.select_related("village__district").get(pk=farmer_id)
    if district_id is None:
        if farmer.village_id:
            district_id = farmer.village.district_id
        else:
            first_district = District.objects.order_by("name", "pk").first()
            district_id = first_district.pk if first_district else None
    if district_id is None:
        return [], False
    villages = list(Village.objects.filter(district_id=district_id).order_by("name", "pk"))
    if farmer.village_id and farmer.village.district_id == district_id:
        villages.sort(key=lambda item: (item.pk != farmer.village_id, item.name, item.pk))
    has_other_districts = District.objects.count() > 1
    return villages, has_other_districts


def _all_districts() -> list[District]:
    return list(District.objects.order_by("name", "pk"))


def _get_village(village_id: int) -> Village | None:
    return Village.objects.select_related("district").filter(pk=village_id).first()


def _area_exceeds_limit(village_id: int, area_value: Decimal, area_unit: str, max_acres: Decimal | None = None) -> bool:
    village = Village.objects.select_related("district").get(pk=village_id)
    if max_acres is None:
        max_acres = TelegramBookingLimits.current().max_area_acres
    acres = area_value * village.district.bigha_to_acre if area_unit == Booking.AreaUnit.BIGHA else area_value
    return acres.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) > max_acres


def _summary_data(machine_type_id: int, village_id: int) -> tuple[MachineType, Village]:
    machine_type = MachineType.objects.get(pk=machine_type_id)
    village = Village.objects.select_related("district").get(pk=village_id)
    return machine_type, village


def _create_booking_sync(draft: dict) -> Booking:
    farmer = Farmer.objects.get(pk=draft["farmer_id"])
    machine_type = MachineType.objects.get(pk=draft["machine_type_id"])
    village = Village.objects.select_related("district").get(pk=draft["village_id"])
    notes = f"फसल / Crop: {draft['crop']}" if draft.get("crop") else ""
    return create_booking_from_bot(
        farmer=farmer,
        machine_type=machine_type,
        village=village,
        area_value=Decimal(draft["area_value"]),
        area_unit=draft["area_unit"],
        preferred_from=date.fromisoformat(draft["preferred_from"]),
        preferred_to=date.fromisoformat(draft["preferred_to"]),
        raw_message=draft.get("raw_message", ""),
        notes=notes,
        source=draft.get("source", Booking.Source.TELEGRAM_BUTTONS),
    )


def _own_cancellable_booking(farmer_id: int, booking_id: int) -> Booking | None:
    return Booking.objects.filter(
        pk=booking_id,
        farmer_id=farmer_id,
        status__in=(Booking.Status.REQUESTED, Booking.Status.QUEUED),
    ).first()


def _cancel_booking_sync(farmer_id: int, booking_id: int) -> tuple[bool, str]:
    farmer = Farmer.objects.get(pk=farmer_id)
    booking = Booking.objects.filter(pk=booking_id).first()
    if booking is None:
        return False, "not_found"
    try:
        farmer_cancel_booking(farmer, booking)
    except (ValidationError, InvalidTransition):
        return False, "not_allowed"
    return True, "cancelled"


def _unpaid_bills_for_farmer(farmer_id: int) -> list[Bill]:
    return list(
        with_balances(Bill.objects.filter(farmer_id=farmer_id, status__in=UNPAID))
        .filter(outstanding__gt=0)
        .order_by("due_date", "pk")
    )


def _machine_type_keyboard(machine_types: list[MachineType], lang: str) -> InlineKeyboardMarkup:
    rows = []
    units_hi = {
        MachineType.BillingUnit.HOUR: "घंटा",
        MachineType.BillingUnit.ACRE: "एकड़",
        MachineType.BillingUnit.DAY: "दिन",
    }
    for mt in machine_types:
        unit = pick(lang, units_hi[mt.billing_unit], mt.get_billing_unit_display().removeprefix("per "))
        rows.append([
            InlineKeyboardButton(f"{mt.name}: {inr(mt.rate)}/{unit}", callback_data=f"book:mt:{mt.pk}")
        ])
    rows.append([cancel_button(lang)])
    return InlineKeyboardMarkup(rows)


def _village_keyboard(villages: list[Village], show_change_district: bool, lang: str) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(v.name, callback_data=f"book:vil:{v.pk}")] for v in villages]
    if show_change_district:
        rows.append([InlineKeyboardButton(pick(lang, "जिला बदलें", "Change district"), callback_data="book:districts")])
    rows.append([cancel_button(lang)])
    return InlineKeyboardMarkup(rows)


async def _require_linked_farmer(update: Update, context: ContextTypes.DEFAULT_TYPE) -> Farmer | None:
    chat_id = update.effective_chat.id
    user = update.effective_user
    telegram_language = user.language_code if user else None
    account = await identity.get_linked_account(chat_id)
    if account is None or account[0] != "farmer":
        await context.bot.send_message(
            chat_id=chat_id,
            text=pick(telegram_language, CONTACT_REQUEST_HI, CONTACT_REQUEST_EN),
            reply_markup=share_contact_keyboard(telegram_language),
        )
        return None
    _, farmer = account
    context.user_data["lang"] = (
        context.user_data.get("lang_explicit")
        or farmer.preferred_language
        or Farmer.Language.HINDI
    )
    return farmer


def _farmer_lang(context: ContextTypes.DEFAULT_TYPE) -> str:
    return context.user_data.get("lang") or Farmer.Language.HINDI


async def _prompt_machine_type(chat_id: int, context: ContextTypes.DEFAULT_TYPE, lang: str) -> int:
    machine_types = await sync_to_async(_active_machine_types, thread_sensitive=True)()
    if not machine_types:
        context.user_data.pop("booking", None)
        await context.bot.send_message(
            chat_id=chat_id,
            text=pick(
                lang,
                "अभी कोई सक्रिय मशीन उपलब्ध नहीं है। कृपया ऑफिस से संपर्क करें।",
                "No active equipment is available right now. Please contact the office.",
            ),
        )
        return ConversationHandler.END
    await context.bot.send_message(
        chat_id=chat_id,
        text=pick(lang, "कौन-सी मशीन चाहिए?", "Which equipment do you need?"),
        reply_markup=_machine_type_keyboard(machine_types, lang),
    )
    return MACHINE_TYPE


async def _prompt_village(
    chat_id: int, context: ContextTypes.DEFAULT_TYPE, draft: dict, lang: str
) -> int:
    villages, has_other_districts = await sync_to_async(_village_choices, thread_sensitive=True)(
        draft["farmer_id"]
    )
    if not villages:
        context.user_data.pop("booking", None)
        await context.bot.send_message(
            chat_id=chat_id,
            text=pick(
                lang,
                "कोई गाँव उपलब्ध नहीं है। कृपया ऑफिस से संपर्क करें।",
                "No villages found. Please contact the office.",
            ),
        )
        return ConversationHandler.END
    await context.bot.send_message(
        chat_id=chat_id,
        text=pick(lang, "किस गाँव में काम करवाना है?", "Which village is the field in?"),
        reply_markup=_village_keyboard(villages, has_other_districts, lang),
    )
    return VILLAGE


async def _prompt_area_unit(chat_id: int, context: ContextTypes.DEFAULT_TYPE, lang: str) -> int:
    await context.bot.send_message(
        chat_id=chat_id,
        text=pick(lang, "क्षेत्रफल की इकाई चुनें:", "Choose the area unit:"),
        reply_markup=area_unit_keyboard(lang),
    )
    return AREA_UNIT


async def _prompt_area_value(chat_id: int, context: ContextTypes.DEFAULT_TYPE, lang: str) -> int:
    await context.bot.send_message(
        chat_id=chat_id,
        text=pick(
            lang,
            "खेत का क्षेत्रफल लिखें (जैसे 2.5 या २.५):",
            "Type the field area (for example 2.5):",
        ),
        reply_markup=cancel_only_keyboard(lang),
    )
    return AREA_VALUE


async def _prompt_crop(chat_id: int, context: ContextTypes.DEFAULT_TYPE, lang: str) -> int:
    await context.bot.send_message(
        chat_id=chat_id,
        text=pick(lang, CROP_PROMPT_HI, CROP_PROMPT_EN),
        reply_markup=crop_keyboard(lang),
    )
    return CROP


async def _prompt_when(chat_id: int, context: ContextTypes.DEFAULT_TYPE, lang: str) -> int:
    await context.bot.send_message(
        chat_id=chat_id,
        text=pick(lang, "मशीन कब चाहिए?", "When do you need the equipment?"),
        reply_markup=when_keyboard(lang),
    )
    return WHEN


async def _advance_booking(
    chat_id: int, context: ContextTypes.DEFAULT_TYPE, draft: dict
) -> int:
    """Move to the first missing step of the booking conversation."""
    lang = _farmer_lang(context)
    if "machine_type_id" not in draft:
        return await _prompt_machine_type(chat_id, context, lang)
    if "village_id" not in draft:
        return await _prompt_village(chat_id, context, draft, lang)
    if "area_unit" not in draft:
        return await _prompt_area_unit(chat_id, context, lang)
    if "area_value" not in draft:
        return await _prompt_area_value(chat_id, context, lang)
    if not draft.get("from_voice") and not draft.get("crop_done"):
        return await _prompt_crop(chat_id, context, lang)
    if "preferred_from" not in draft or "preferred_to" not in draft:
        return await _prompt_when(chat_id, context, lang)
    return await _send_confirmation_summary(
        chat_id,
        context,
        date.fromisoformat(draft["preferred_from"]),
        date.fromisoformat(draft["preferred_to"]),
    )


async def start_booking(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()

    farmer = await _require_linked_farmer(update, context)
    if farmer is None:
        return ConversationHandler.END

    lang = _farmer_lang(context)
    context.user_data["booking"] = {"farmer_id": farmer.pk}
    return await _prompt_machine_type(update.effective_chat.id, context, lang)


async def prompt_voice_booking(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.callback_query.answer()
    farmer = await _require_linked_farmer(update, context)
    if farmer is None:
        return ConversationHandler.END
    lang = _farmer_lang(context)
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=pick(
            lang,
            "अपनी बुकिंग के लिए वॉइस नोट भेजें।",
            "Send a voice note for your booking.",
        ),
        reply_markup=cancel_only_keyboard(lang),
    )
    return VOICE


async def start_voice_booking(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Entry point for farmer voice notes: transcribe/extract with AI, then continue in flow."""
    chat_id = update.effective_chat.id
    user = update.effective_user
    telegram_language = user.language_code if user else None

    account = await identity.get_linked_account(chat_id)
    if account is None:
        await context.bot.send_message(
            chat_id=chat_id,
            text=pick(telegram_language, CONTACT_REQUEST_HI, CONTACT_REQUEST_EN),
            reply_markup=share_contact_keyboard(telegram_language),
        )
        return ConversationHandler.END
    if account[0] != "farmer":
        lang = context.user_data.get("lang") or telegram_language or "hi"
        await context.bot.send_message(
            chat_id=chat_id,
            text=pick(
                lang,
                "आवाज़ से बुकिंग केवल किसानों के लिए है।",
                "Voice booking is only for farmers.",
            ),
        )
        return ConversationHandler.END

    _, farmer = account
    lang = (
        context.user_data.get("lang_explicit")
        or farmer.preferred_language
        or Farmer.Language.HINDI
    )
    context.user_data["lang"] = lang

    active_types = await sync_to_async(_active_machine_types, thread_sensitive=True)()
    if not active_types:
        await context.bot.send_message(
            chat_id=chat_id,
            text=pick(
                lang,
                "अभी कोई सक्रिय मशीन उपलब्ध नहीं है। कृपया ऑफिस से संपर्क करें।",
                "No active equipment is available right now. Please contact the office.",
            ),
        )
        return ConversationHandler.END

    try:
        voice = update.effective_message.voice
        tg_file = await voice.get_file()
        audio_bytes = bytes(await tg_file.download_as_bytearray())
        ai_draft = await sync_to_async(voice_to_booking, thread_sensitive=True)(audio_bytes)
        draft, has_match = await sync_to_async(_match_voice_draft_sync, thread_sensitive=True)(
            farmer.pk, ai_draft
        )
    except (AIUnavailable, Exception):
        has_match = False
        draft = {"farmer_id": farmer.pk}

    if not has_match:
        context.user_data["booking"] = {"farmer_id": farmer.pk}
        await context.bot.send_message(chat_id=chat_id, text=pick(lang, VOICE_FALLBACK_HI, VOICE_FALLBACK_EN))
        return await _prompt_machine_type(chat_id, context, lang)

    context.user_data["booking"] = draft
    return await _advance_booking(chat_id, context, draft)


async def choose_machine_type(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    lang = _farmer_lang(context)
    draft = context.user_data.get("booking")
    if not draft:
        return ConversationHandler.END

    mt_id = int(query.data.split(":")[2])
    mt = await sync_to_async(_is_active_machine_type, thread_sensitive=True)(mt_id)
    if mt is None:
        return await _prompt_machine_type(update.effective_chat.id, context, lang)

    draft["machine_type_id"] = mt.pk
    return await _advance_booking(update.effective_chat.id, context, draft)


async def show_districts(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    lang = _farmer_lang(context)
    districts = await sync_to_async(_all_districts, thread_sensitive=True)()
    rows = [[InlineKeyboardButton(d.name, callback_data=f"book:dist:{d.pk}")] for d in districts]
    rows.append([cancel_button(lang)])
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=pick(lang, "जिला चुनें:", "Choose a district:"),
        reply_markup=InlineKeyboardMarkup(rows),
    )
    return VILLAGE


async def choose_district(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    lang = _farmer_lang(context)
    draft = context.user_data.get("booking")
    if not draft:
        return ConversationHandler.END

    district_id = int(query.data.split(":")[2])
    villages, has_other_districts = await sync_to_async(_village_choices, thread_sensitive=True)(
        draft["farmer_id"], district_id
    )
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=pick(lang, "गाँव चुनें:", "Choose a village:"),
        reply_markup=_village_keyboard(villages, has_other_districts, lang),
    )
    return VILLAGE


async def choose_village(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    draft = context.user_data.get("booking")
    if not draft:
        return ConversationHandler.END

    village_id = int(query.data.split(":")[2])
    village = await sync_to_async(_get_village, thread_sensitive=True)(village_id)
    if village is None:
        return VILLAGE

    draft["village_id"] = village.pk
    if "area_value" in draft and "area_unit" in draft:
        too_large = await sync_to_async(_area_exceeds_limit, thread_sensitive=True)(
            village.pk, Decimal(draft["area_value"]), draft["area_unit"]
        )
        if too_large:
            draft.pop("area_value", None)
    return await _advance_booking(update.effective_chat.id, context, draft)


async def choose_area_unit(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    draft = context.user_data.get("booking")
    if not draft:
        return ConversationHandler.END

    draft["area_unit"] = query.data.split(":")[2]
    if "area_value" in draft and "village_id" in draft:
        too_large = await sync_to_async(_area_exceeds_limit, thread_sensitive=True)(
            draft["village_id"], Decimal(draft["area_value"]), draft["area_unit"]
        )
        if too_large:
            draft.pop("area_value", None)
    return await _advance_booking(update.effective_chat.id, context, draft)


async def receive_area_value(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    lang = _farmer_lang(context)
    draft = context.user_data.get("booking")
    if not draft:
        return ConversationHandler.END

    area = parse_area_number(update.effective_message.text)
    if area is None:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(
                lang,
                "कृपया 0 से बड़ा सही नंबर लिखें (जैसे 2.5 या २.५):",
                "Please enter a valid number greater than 0 (for example 2.5):",
            ),
            reply_markup=cancel_only_keyboard(lang),
        )
        return AREA_VALUE

    limits = await sync_to_async(TelegramBookingLimits.current, thread_sensitive=True)()
    too_large = await sync_to_async(_area_exceeds_limit, thread_sensitive=True)(
        draft["village_id"], area, draft["area_unit"], limits.max_area_acres
    )
    if too_large:
        max_area = f"{limits.max_area_acres:.2f}".rstrip("0").rstrip(".")
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(
                lang,
                f"क्षेत्रफल {max_area} एकड़ से अधिक नहीं हो सकता। कृपया छोटा नंबर लिखें:",
                f"Area cannot be more than {max_area} acres. Please enter a smaller number:",
            ),
            reply_markup=cancel_only_keyboard(lang),
        )
        return AREA_VALUE

    draft["area_value"] = str(area)
    return await _advance_booking(update.effective_chat.id, context, draft)


async def receive_crop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    lang = _farmer_lang(context)
    draft = context.user_data.get("booking")
    if not draft:
        return ConversationHandler.END

    crop = (update.effective_message.text or "").strip()
    if not crop or len(crop) > 100:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(lang, CROP_ERROR_HI, CROP_ERROR_EN),
            reply_markup=crop_keyboard(lang),
        )
        return CROP

    draft["crop"] = crop
    draft["crop_done"] = True
    return await _advance_booking(update.effective_chat.id, context, draft)


async def skip_crop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    draft = context.user_data.get("booking")
    if not draft:
        return ConversationHandler.END

    draft.pop("crop", None)
    draft["crop_done"] = True
    return await _advance_booking(update.effective_chat.id, context, draft)


def _when_dates(choice: str, today: date) -> tuple[date, date]:
    if choice == "today":
        return today, today
    if choice == "tomorrow":
        tomorrow = today + timedelta(days=1)
        return tomorrow, tomorrow
    if choice == "this_week":
        sunday = today + timedelta(days=6 - today.weekday())
        return today, sunday
    next_monday = today + timedelta(days=7 - today.weekday())
    return next_monday, next_monday + timedelta(days=6)


async def _send_confirmation_summary(
    chat_id: int, context: ContextTypes.DEFAULT_TYPE, preferred_from: date, preferred_to: date
) -> int:
    lang = _farmer_lang(context)
    draft = context.user_data["booking"]
    draft["preferred_from"] = preferred_from.isoformat()
    draft["preferred_to"] = preferred_to.isoformat()

    machine_type, village = await sync_to_async(_summary_data, thread_sensitive=True)(
        draft["machine_type_id"], draft["village_id"]
    )
    area_value = Decimal(draft["area_value"])
    area_unit = draft["area_unit"]
    acres = area_value * village.district.bigha_to_acre if area_unit == Booking.AreaUnit.BIGHA else area_value
    acres = acres.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    estimate = estimate_price(machine_type, acres, preferred_from, preferred_to)
    date_text = (
        f"{preferred_from:%d/%m/%Y}"
        if preferred_from == preferred_to
        else f"{preferred_from:%d/%m/%Y} – {preferred_to:%d/%m/%Y}"
    )
    area_num = f"{area_value:.2f}".rstrip("0").rstrip(".")
    acres_num = f"{acres:.2f}".rstrip("0").rstrip(".")

    unit_hi = "बीघा" if area_unit == Booking.AreaUnit.BIGHA else "एकड़"
    unit_en = "Bigha" if area_unit == Booking.AreaUnit.BIGHA else "Acre"

    crop = draft.get("crop")
    crop_line_hi = f"\nफसल: {crop}" if crop else ""
    crop_line_en = f"\nCrop: {crop}" if crop else ""

    est_line_hi = est_line_en = ""
    if estimate:
        rate_str = inr(estimate["rate"])
        if estimate["total"] is not None:
            total_str = inr(estimate["total"])
            bill_unit_hi = "एकड़" if estimate["unit"] == MachineType.BillingUnit.ACRE else "दिन"
            bill_unit_en = "acre" if estimate["unit"] == MachineType.BillingUnit.ACRE else "day"
            est_line_hi = f"\nअनुमानित राशि: {total_str} ({rate_str}/{bill_unit_hi})"
            est_line_en = f"\nEstimated price: {total_str} ({rate_str}/{bill_unit_en})"
        else:
            est_line_hi = f"\nदर: {rate_str}/घंटा (मीटर के अनुसार)"
            est_line_en = f"\nRate: {rate_str}/hour (billed from hour meter)"

    summary_hi = (
        f"कृपया बुकिंग जांचें:\n"
        f"मशीन: {machine_type.name}\n"
        f"गाँव: {village.name}\n"
        f"क्षेत्रफल: {area_num} {unit_hi} ({acres_num} एकड़)"
        f"{crop_line_hi}\n"
        f"तारीख: {date_text}"
        f"{est_line_hi}"
    )
    summary_en = (
        f"Please confirm your booking:\n"
        f"Equipment: {machine_type.name}\n"
        f"Village: {village.name}\n"
        f"Area: {area_num} {unit_en} ({acres_num} acres)"
        f"{crop_line_en}\n"
        f"Dates: {date_text}"
        f"{est_line_en}"
    )
    await context.bot.send_message(
        chat_id=chat_id,
        text=pick(lang, summary_hi, summary_en),
        reply_markup=confirm_booking_keyboard(lang),
    )
    return CONFIRM


async def choose_when(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    lang = _farmer_lang(context)
    if not context.user_data.get("booking"):
        return ConversationHandler.END

    choice = query.data.split(":")[2]
    if choice == "custom":
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(
                lang,
                "तारीख DD-MM या DD-MM-YYYY में लिखें (जैसे 25-12):",
                "Type a date as DD-MM or DD-MM-YYYY (for example 25-12):",
            ),
            reply_markup=cancel_only_keyboard(lang),
        )
        return CUSTOM_DATE

    today = _ist_today()
    preferred_from, preferred_to = _when_dates(choice, today)
    limits = await sync_to_async(TelegramBookingLimits.current, thread_sensitive=True)()
    if (
        preferred_from > today + timedelta(days=limits.max_advance_days)
        or (preferred_to - preferred_from).days > limits.max_range_days
    ):
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(
                lang,
                f"बुकिंग {limits.max_advance_days} दिन पहले तक और {limits.max_range_days} दिन की तारीख सीमा में हो सकती है।",
                f"Bookings can start up to {limits.max_advance_days} days ahead with a date window of up to {limits.max_range_days} days.",
            ),
        )
        return await _prompt_when(update.effective_chat.id, context, lang)
    return await _send_confirmation_summary(
        update.effective_chat.id, context, preferred_from, preferred_to
    )


async def receive_custom_date(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    lang = _farmer_lang(context)
    if not context.user_data.get("booking"):
        return ConversationHandler.END

    today = _ist_today()
    parsed = parse_custom_date(update.effective_message.text, today)
    limits = await sync_to_async(TelegramBookingLimits.current, thread_sensitive=True)()
    if parsed is None or not today <= parsed <= today + timedelta(days=limits.max_advance_days):
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(
                lang,
                f"कृपया आज से {limits.max_advance_days} दिन के अंदर की सही तारीख DD-MM या DD-MM-YYYY में लिखें:",
                f"Please enter a valid date within {limits.max_advance_days} days as DD-MM or DD-MM-YYYY:",
            ),
            reply_markup=cancel_only_keyboard(lang),
        )
        return CUSTOM_DATE

    return await _send_confirmation_summary(update.effective_chat.id, context, parsed, parsed)


async def confirm_booking(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    lang = _farmer_lang(context)
    draft = context.user_data.get("booking")
    if not draft:
        return ConversationHandler.END

    try:
        booking = await sync_to_async(_create_booking_sync, thread_sensitive=True)(draft)
    except ValidationError as exc:
        context.user_data.pop("booking", None)
        detail = " ".join(exc.messages)
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(lang, f"बुकिंग नहीं बन सकी: {detail}", f"Could not create booking: {detail}"),
        )
        return ConversationHandler.END

    context.user_data.pop("booking", None)
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=pick(
            lang,
            f"बुकिंग मिल गई! नंबर #{booking.pk}। ऑफिस मशीन तय करके आपको संदेश भेजेगा।",
            f"Booking received! Number #{booking.pk}. The office will assign a machine and send you a message.",
        ),
    )
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=pick(lang, MENU_PROMPT_HI, MENU_PROMPT_EN),
        reply_markup=farmer_menu(lang),
    )
    return ConversationHandler.END


async def change_booking(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    lang = _farmer_lang(context)
    draft = context.user_data.get("booking")
    if not draft:
        return ConversationHandler.END
    context.user_data["booking"] = {"farmer_id": draft["farmer_id"]}
    return await _prompt_machine_type(update.effective_chat.id, context, lang)


async def cancel_booking(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if update.callback_query:
        await update.callback_query.answer()
    lang = _farmer_lang(context)
    context.user_data.pop("booking", None)
    if update.effective_chat:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(lang, "बुकिंग प्रक्रिया रद्द कर दी गई।", "Booking cancelled."),
        )
    return ConversationHandler.END


async def escape_to_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.pop("booking", None)
    await start(update, context)
    return ConversationHandler.END


async def timeout_booking(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    lang = _farmer_lang(context)
    context.user_data.pop("booking", None)
    if update and update.effective_chat:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(
                lang,
                "समय समाप्त हो गया। फिर से शुरू करने के लिए /start भेजें।",
                "Session timed out. Send /start to begin again.",
            ),
        )
    return ConversationHandler.END


def booking_conversation_handler() -> ConversationHandler:
    """Build the ConversationHandler for the farmer 'Book Equipment' (buttons + voice) flow."""
    private_text = filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE
    return ConversationHandler(
        entry_points=[
            CallbackQueryHandler(start_booking, pattern=r"^(?:menu:book|book:start)$"),
            CallbackQueryHandler(prompt_voice_booking, pattern=r"^book:voice$"),
            MessageHandler(filters.VOICE & filters.ChatType.PRIVATE, start_voice_booking),
        ],
        states={
            VOICE: [
                MessageHandler(filters.VOICE & filters.ChatType.PRIVATE, start_voice_booking),
            ],
            MACHINE_TYPE: [
                CallbackQueryHandler(choose_machine_type, pattern=r"^book:mt:\d+$"),
            ],
            VILLAGE: [
                CallbackQueryHandler(choose_village, pattern=r"^book:vil:\d+$"),
                CallbackQueryHandler(show_districts, pattern=r"^book:districts$"),
                CallbackQueryHandler(choose_district, pattern=r"^book:dist:\d+$"),
            ],
            AREA_UNIT: [
                CallbackQueryHandler(choose_area_unit, pattern=r"^book:unit:(?:BIGHA|ACRE)$"),
            ],
            AREA_VALUE: [
                MessageHandler(private_text, receive_area_value),
            ],
            CROP: [
                CallbackQueryHandler(skip_crop, pattern=r"^book:crop:skip$"),
                MessageHandler(private_text, receive_crop),
            ],
            WHEN: [
                CallbackQueryHandler(
                    choose_when, pattern=r"^book:when:(?:today|tomorrow|this_week|next_week|custom)$"
                ),
            ],
            CUSTOM_DATE: [
                MessageHandler(private_text, receive_custom_date),
            ],
            CONFIRM: [
                CallbackQueryHandler(confirm_booking, pattern=r"^book:confirm$"),
                CallbackQueryHandler(change_booking, pattern=r"^book:change$"),
            ],
            ConversationHandler.TIMEOUT: [
                TypeHandler(Update, timeout_booking),
            ],
        },
        fallbacks=[
            CommandHandler(["start", "help"], escape_to_menu, filters=filters.ChatType.PRIVATE),
            CommandHandler("cancel", cancel_booking, filters=filters.ChatType.PRIVATE),
            CallbackQueryHandler(cancel_booking, pattern=r"^book:cancel$"),
        ],
        allow_reentry=True,
        conversation_timeout=timedelta(minutes=settings.BOT_CONVERSATION_TIMEOUT_MINUTES),
    )


async def show_my_bookings(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """List the farmer's recent bookings with cancel buttons for open ones."""
    farmer = await _require_linked_farmer(update, context)
    if farmer is None:
        return
    lang = _farmer_lang(context)
    bookings = await sync_to_async(farmer_bookings, thread_sensitive=True)(farmer)
    if not bookings:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(lang, "अभी आपकी कोई बुकिंग नहीं है।", "You have no bookings yet."),
        )
        return

    lines = [pick(lang, "आपकी बुकिंग:", "Your bookings:")]
    buttons = []
    for booking in bookings:
        lines.append(booking_summary_text(booking, lang))
        if booking.status in (Booking.Status.REQUESTED, Booking.Status.QUEUED):
            buttons.append([
                InlineKeyboardButton(
                    pick(lang, f"रद्द करें #{booking.pk}", f"Cancel #{booking.pk}"),
                    callback_data=f"bk:cancel:{booking.pk}",
                )
            ])
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text="\n".join(lines),
        reply_markup=InlineKeyboardMarkup(buttons) if buttons else None,
    )


async def booking_cancel_action(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle bk:cancel:<id>, bk:cancel_yes:<id>, and bk:cancel_no:<id> callbacks."""
    query = update.callback_query
    await query.answer()

    farmer = await _require_linked_farmer(update, context)
    if farmer is None:
        return
    lang = _farmer_lang(context)
    _, action, raw_id = query.data.split(":")
    booking_id = int(raw_id)

    if action == "cancel":
        booking = await sync_to_async(_own_cancellable_booking, thread_sensitive=True)(
            farmer.pk, booking_id
        )
        if booking is None:
            await context.bot.send_message(
                chat_id=update.effective_chat.id,
                text=pick(lang, "यह बुकिंग रद्द नहीं की जा सकती।", "This booking cannot be cancelled."),
            )
            return
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(
                lang,
                f"क्या आप वाकई बुकिंग #{booking.pk} रद्द करना चाहते हैं?",
                f"Are you sure you want to cancel booking #{booking.pk}?",
            ),
            reply_markup=InlineKeyboardMarkup([
                [
                    InlineKeyboardButton(pick(lang, "हाँ", "Yes"), callback_data=f"bk:cancel_yes:{booking.pk}"),
                    InlineKeyboardButton(pick(lang, "नहीं", "No"), callback_data=f"bk:cancel_no:{booking.pk}"),
                ]
            ]),
        )
        return

    if action == "cancel_yes":
        ok, _ = await sync_to_async(_cancel_booking_sync, thread_sensitive=True)(
            farmer.pk, booking_id
        )
        if ok:
            text = pick(
                lang,
                f"बुकिंग #{booking_id} रद्द कर दी गई है।",
                f"Booking #{booking_id} has been cancelled.",
            )
        else:
            text = pick(lang, "यह बुकिंग रद्द नहीं की जा सकती।", "This booking cannot be cancelled.")
        await context.bot.send_message(chat_id=update.effective_chat.id, text=text)
        return

    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=pick(lang, f"बुकिंग #{booking_id} बनी रहेगी।", f"Booking #{booking_id} is kept."),
    )


async def show_my_bills(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """List unpaid bills and the configured UPI ID (read-only)."""
    farmer = await _require_linked_farmer(update, context)
    if farmer is None:
        return
    lang = _farmer_lang(context)
    bills = await sync_to_async(_unpaid_bills_for_farmer, thread_sensitive=True)(farmer.pk)
    if not bills:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(lang, "आपका कोई बिल बाकी नहीं है।", "You have no unpaid bills."),
        )
        return

    lines = [pick(lang, "आपके बाकी बिल:", "Your unpaid bills:")]
    for bill in bills:
        balance = inr(bill.outstanding)
        if lang.lower().startswith("hi"):
            lines.append(f"• {bill.number}: {balance} बाकी (देय तिथि {bill.due_date:%d/%m/%Y})")
        else:
            lines.append(f"• {bill.number}: {balance} due (due {bill.due_date:%d/%m/%Y})")
    if settings.UPI_VPA:
        lines.append(
            pick(
                lang,
                f"UPI से भुगतान करें: {settings.UPI_VPA}",
                f"Pay via UPI: {settings.UPI_VPA}",
            )
        )
    await context.bot.send_message(chat_id=update.effective_chat.id, text="\n".join(lines))
