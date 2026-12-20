"""Farmer booking conversation and Telegram prompts."""

from datetime import date, timedelta
from decimal import Decimal

from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.exceptions import ValidationError
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    CallbackQueryHandler, CommandHandler, ContextTypes, ConversationHandler,
    MessageHandler, TypeHandler, filters,
)

from bookings.estimates import estimate_price
from bookings.models import COMMON_CROPS, Booking, crop_label
from bookings.services import booking_today
from bot.handlers.access import farmer_language, require_linked_farmer
from bot.handlers.start import GREETING_FILTER, MENU_PROMPT_EN, MENU_PROMPT_HI, show_menu, start
from bot.keyboards import (
    area_unit_keyboard, cancel_only_keyboard, confirm_booking_keyboard,
    crop_keyboard, farmer_menu, nav_row, when_keyboard,
)
from bot.language import pick
from bot.services.screen import show
from bot.services.booking_data import (
    active_machine_types, all_districts, area_exceeds_limit, create_booking,
    get_saved_field, get_village, get_active_machine_type, saved_fields, summary_data, village_choices,
)
from bot.services.parsing import parse_area_number, parse_custom_date
from bot.services.voice import voice_booking_draft
from core.formatting import format_decimal
from core.models import FarmField, MachineType, TelegramBookingLimits, Village
from dashboard.templatetags.ks import inr


MACHINE_TYPE, VILLAGE, AREA_UNIT, AREA_VALUE, CROP, WHEN, CUSTOM_DATE, CONFIRM, VOICE, FIELD = range(10)


CROP_PROMPT_HI = "यह काम किस फसल के लिए है? नीचे से चुनें या दूसरी फसल का नाम लिखें।"


CROP_PROMPT_EN = "Which crop is this job for? Tap one below or type another crop."


CROP_ERROR_HI = "कृपया फसल का नाम दर्ज करें (अधिकतम 100 अक्षर)।"


CROP_ERROR_EN = "Please enter a crop name (up to 100 characters)."


VOICE_FALLBACK_HI = "आवाज़ समझ नहीं आई। बटन से बुक करें।"


VOICE_FALLBACK_EN = "Couldn't understand the voice note. Book with the buttons."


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
    rows.append(nav_row(lang))
    return InlineKeyboardMarkup(rows)


def _village_keyboard(villages: list[Village], show_change_district: bool, lang: str) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(v.name, callback_data=f"book:vil:{v.pk}")] for v in villages]
    if show_change_district:
        rows.append([InlineKeyboardButton(pick(lang, "जिला बदलें", "Change district"), callback_data="book:districts")])
    rows.append(nav_row(lang))
    return InlineKeyboardMarkup(rows)


def _field_keyboard(fields: list[FarmField], lang: str) -> InlineKeyboardMarkup:
    units = {"BIGHA": pick(lang, "बीघा", "bigha"), "ACRE": pick(lang, "एकड़", "acre")}
    rows = [
        [InlineKeyboardButton(
            f"{field.village.name} · {format_decimal(field.area_value)} {units[field.area_unit]}",
            callback_data=f"book:field:{field.pk}",
        )]
        for field in fields
    ]
    rows.append([InlineKeyboardButton(pick(lang, "➕ नया खेत", "➕ New field"), callback_data="book:field:new")])
    rows.append(nav_row(lang))
    return InlineKeyboardMarkup(rows)


async def _prompt_field(chat_id: int, context: ContextTypes.DEFAULT_TYPE, fields: list[FarmField], lang: str) -> int:
    await show(context,
        chat_id=chat_id,
        text=pick(lang, "किस खेत के लिए? आपके सहेजे हुए खेत:", "Which field? Your saved fields:"),
        reply_markup=_field_keyboard(fields, lang),
    )
    return FIELD


async def _prompt_machine_type(chat_id: int, context: ContextTypes.DEFAULT_TYPE, lang: str) -> int:
    machine_types = await sync_to_async(active_machine_types, thread_sensitive=True)()
    if not machine_types:
        context.user_data.pop("booking", None)
        await show(context,
            chat_id=chat_id,
            text=pick(
                lang,
                "अभी कोई सक्रिय मशीन उपलब्ध नहीं है। कृपया ऑफिस से संपर्क करें।",
                "No active equipment is available right now. Please contact the office.",
            ),
        )
        return ConversationHandler.END
    await show(context,
        chat_id=chat_id,
        text=pick(lang, "कौन-सी मशीन चाहिए?", "Which equipment do you need?"),
        reply_markup=_machine_type_keyboard(machine_types, lang),
    )
    return MACHINE_TYPE


async def _prompt_village(
    chat_id: int, context: ContextTypes.DEFAULT_TYPE, draft: dict, lang: str
) -> int:
    villages, has_other_districts = await sync_to_async(village_choices, thread_sensitive=True)(
        draft["farmer_id"]
    )
    if not villages:
        context.user_data.pop("booking", None)
        await show(context,
            chat_id=chat_id,
            text=pick(
                lang,
                "कोई गाँव उपलब्ध नहीं है। कृपया ऑफिस से संपर्क करें।",
                "No villages found. Please contact the office.",
            ),
        )
        return ConversationHandler.END
    await show(context,
        chat_id=chat_id,
        text=pick(lang, "किस गाँव में काम करवाना है?", "Which village is the field in?"),
        reply_markup=_village_keyboard(villages, has_other_districts, lang),
    )
    return VILLAGE


async def _prompt_area_unit(chat_id: int, context: ContextTypes.DEFAULT_TYPE, lang: str) -> int:
    await show(context,
        chat_id=chat_id,
        text=pick(lang, "क्षेत्रफल की इकाई चुनें:", "Choose the area unit:"),
        reply_markup=area_unit_keyboard(lang),
    )
    return AREA_UNIT


async def _prompt_area_value(chat_id: int, context: ContextTypes.DEFAULT_TYPE, lang: str) -> int:
    await show(context,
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
    await show(context,
        chat_id=chat_id,
        text=pick(lang, CROP_PROMPT_HI, CROP_PROMPT_EN),
        reply_markup=crop_keyboard(lang),
    )
    return CROP


async def _prompt_when(chat_id: int, context: ContextTypes.DEFAULT_TYPE, lang: str) -> int:
    await show(context,
        chat_id=chat_id,
        text=pick(lang, "मशीन कब चाहिए?", "When do you need the equipment?"),
        reply_markup=when_keyboard(lang),
    )
    return WHEN


async def _advance_booking(
    chat_id: int, context: ContextTypes.DEFAULT_TYPE, draft: dict
) -> int:
    """Move to the first missing step of the booking conversation."""
    lang = farmer_language(context)
    draft.pop("_view", None)
    if "machine_type_id" not in draft:
        return await _prompt_machine_type(chat_id, context, lang)
    if "village_id" not in draft and "field_asked" not in draft:
        fields = await sync_to_async(saved_fields, thread_sensitive=True)(draft["farmer_id"])
        if fields:
            return await _prompt_field(chat_id, context, fields, lang)
    if "village_id" not in draft:
        return await _prompt_village(chat_id, context, draft, lang)
    if "area_unit" not in draft:
        return await _prompt_area_unit(chat_id, context, lang)
    if "area_value" not in draft:
        return await _prompt_area_value(chat_id, context, lang)
    if not draft.get("crop_done"):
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

    farmer = await require_linked_farmer(update, context)
    if farmer is None:
        return ConversationHandler.END

    lang = farmer_language(context)
    context.user_data["booking"] = {"farmer_id": farmer.pk}
    return await _prompt_machine_type(update.effective_chat.id, context, lang)


async def prompt_voice_booking(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.callback_query.answer()
    farmer = await require_linked_farmer(update, context)
    if farmer is None:
        return ConversationHandler.END
    lang = farmer_language(context)
    await show(context,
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
    farmer = await require_linked_farmer(
        update, context, role_error=("आवाज़ से बुकिंग केवल किसानों के लिए है।", "Voice booking is only for farmers."),
    )
    if farmer is None:
        return ConversationHandler.END
    lang = farmer_language(context)

    active_types = await sync_to_async(active_machine_types, thread_sensitive=True)()
    if not active_types:
        await show(context,
            chat_id=chat_id,
            text=pick(
                lang,
                "अभी कोई सक्रिय मशीन उपलब्ध नहीं है। कृपया ऑफिस से संपर्क करें।",
                "No active equipment is available right now. Please contact the office.",
            ),
        )
        return ConversationHandler.END

    draft, has_match = await voice_booking_draft(update.effective_message.voice, farmer.pk)

    if not has_match:
        context.user_data["booking"] = {"farmer_id": farmer.pk}
        await show(context, chat_id=chat_id, text=pick(lang, VOICE_FALLBACK_HI, VOICE_FALLBACK_EN))
        return await _prompt_machine_type(chat_id, context, lang)

    context.user_data["booking"] = draft
    return await _advance_booking(chat_id, context, draft)


async def choose_machine_type(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    lang = farmer_language(context)
    draft = context.user_data.get("booking")
    if not draft:
        return ConversationHandler.END

    mt_id = int(query.data.split(":")[2])
    mt = await sync_to_async(get_active_machine_type, thread_sensitive=True)(mt_id)
    if mt is None:
        return await _prompt_machine_type(update.effective_chat.id, context, lang)

    draft["machine_type_id"] = mt.pk
    return await _advance_booking(update.effective_chat.id, context, draft)


async def choose_field(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """A saved field fills in the village and area; New field asks for them as usual."""
    query = update.callback_query
    await query.answer()
    draft = context.user_data.get("booking")
    if not draft:
        return ConversationHandler.END

    draft["field_asked"] = True
    choice = query.data.split(":")[2]
    field = None
    if choice != "new":
        field = await sync_to_async(get_saved_field, thread_sensitive=True)(draft["farmer_id"], int(choice))
    if field is not None:
        draft.update(village_id=field.village_id, area_unit=field.area_unit, area_value=str(field.area_value))
        too_large = await sync_to_async(area_exceeds_limit, thread_sensitive=True)(
            field.village_id, field.area_value, field.area_unit
        )
        if too_large:
            draft.pop("area_value", None)
    return await _advance_booking(update.effective_chat.id, context, draft)


async def show_districts(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.callback_query.answer()
    return await _show_district_list(update, context)


async def _show_district_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    lang = farmer_language(context)
    districts = await sync_to_async(all_districts, thread_sensitive=True)()
    rows = [[InlineKeyboardButton(d.name, callback_data=f"book:dist:{d.pk}")] for d in districts]
    rows.append(nav_row(lang))
    if draft := context.user_data.get("booking"):
        draft["_view"] = "districts"
    await show(context,
        chat_id=update.effective_chat.id,
        text=pick(lang, "जिला चुनें:", "Choose a district:"),
        reply_markup=InlineKeyboardMarkup(rows),
    )
    return VILLAGE


async def choose_district(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    lang = farmer_language(context)
    draft = context.user_data.get("booking")
    if not draft:
        return ConversationHandler.END

    district_id = int(query.data.split(":")[2])
    villages, has_other_districts = await sync_to_async(village_choices, thread_sensitive=True)(
        draft["farmer_id"], district_id
    )
    draft["_view"] = "district_villages"
    await show(context,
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
    village = await sync_to_async(get_village, thread_sensitive=True)(village_id)
    if village is None:
        return VILLAGE

    draft["village_id"] = village.pk
    if "area_value" in draft and "area_unit" in draft:
        too_large = await sync_to_async(area_exceeds_limit, thread_sensitive=True)(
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
        too_large = await sync_to_async(area_exceeds_limit, thread_sensitive=True)(
            draft["village_id"], Decimal(draft["area_value"]), draft["area_unit"]
        )
        if too_large:
            draft.pop("area_value", None)
    return await _advance_booking(update.effective_chat.id, context, draft)


async def receive_area_value(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    lang = farmer_language(context)
    draft = context.user_data.get("booking")
    if not draft:
        return ConversationHandler.END

    area = parse_area_number(update.effective_message.text)
    if area is None:
        await show(context,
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
    too_large = await sync_to_async(area_exceeds_limit, thread_sensitive=True)(
        draft["village_id"], area, draft["area_unit"], limits.max_area_acres
    )
    if too_large:
        max_area = format_decimal(limits.max_area_acres)
        await show(context,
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
    lang = farmer_language(context)
    draft = context.user_data.get("booking")
    if not draft:
        return ConversationHandler.END

    crop = (update.effective_message.text or "").strip()
    if not crop or len(crop) > 100:
        await show(context,
            chat_id=update.effective_chat.id,
            text=pick(lang, CROP_ERROR_HI, CROP_ERROR_EN),
            reply_markup=crop_keyboard(lang),
        )
        return CROP

    draft["crop"] = crop
    draft["crop_done"] = True
    return await _advance_booking(update.effective_chat.id, context, draft)


async def choose_crop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    draft = context.user_data.get("booking")
    if not draft:
        return ConversationHandler.END
    index = int(query.data.rsplit(":", 1)[1])
    if index < len(COMMON_CROPS):
        draft["crop"] = COMMON_CROPS[index][0]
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
    lang = farmer_language(context)
    draft = context.user_data["booking"]
    draft.pop("_view", None)
    draft.pop("_snapshot", None)
    draft["preferred_from"] = preferred_from.isoformat()
    draft["preferred_to"] = preferred_to.isoformat()

    machine_type, village = await sync_to_async(summary_data, thread_sensitive=True)(
        draft["machine_type_id"], draft["village_id"]
    )
    area_value = Decimal(draft["area_value"])
    area_unit = draft["area_unit"]
    acres = Booking.calculate_acres(area_value, area_unit, village)

    estimate = estimate_price(machine_type, acres, preferred_from, preferred_to)
    date_text = (
        f"{preferred_from:%d/%m/%Y}"
        if preferred_from == preferred_to
        else f"{preferred_from:%d/%m/%Y} – {preferred_to:%d/%m/%Y}"
    )
    area_num = format_decimal(area_value)
    acres_num = format_decimal(acres)

    unit_hi = "बीघा" if area_unit == Booking.AreaUnit.BIGHA else "एकड़"
    unit_en = "Bigha" if area_unit == Booking.AreaUnit.BIGHA else "Acre"

    crop = draft.get("crop")
    crop_line_hi = f"\nफसल: {crop_label(crop, hindi=True) if crop else 'कोई फसल नहीं'}"
    crop_line_en = f"\nCrop: {crop or 'No crop'}"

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
    await show(context,
        chat_id=chat_id,
        text=pick(lang, summary_hi, summary_en),
        reply_markup=confirm_booking_keyboard(lang),
    )
    return CONFIRM


async def choose_when(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    lang = farmer_language(context)
    if not context.user_data.get("booking"):
        return ConversationHandler.END

    choice = query.data.split(":")[2]
    if choice == "custom":
        context.user_data["booking"]["_view"] = "custom_date"
        await show(context,
            chat_id=update.effective_chat.id,
            text=pick(
                lang,
                "तारीख DD-MM या DD-MM-YYYY में लिखें (जैसे 25-12):",
                "Type a date as DD-MM or DD-MM-YYYY (for example 25-12):",
            ),
            reply_markup=cancel_only_keyboard(lang),
        )
        return CUSTOM_DATE

    today = booking_today()
    preferred_from, preferred_to = _when_dates(choice, today)
    limits = await sync_to_async(TelegramBookingLimits.current, thread_sensitive=True)()
    if (
        preferred_from > today + timedelta(days=limits.max_advance_days)
        or (preferred_to - preferred_from).days > limits.max_range_days
    ):
        await show(context,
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
    lang = farmer_language(context)
    if not context.user_data.get("booking"):
        return ConversationHandler.END

    today = booking_today()
    parsed = parse_custom_date(update.effective_message.text, today)
    limits = await sync_to_async(TelegramBookingLimits.current, thread_sensitive=True)()
    if parsed is None or not today <= parsed <= today + timedelta(days=limits.max_advance_days):
        await show(context,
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
    lang = farmer_language(context)
    draft = context.user_data.get("booking")
    if not draft:
        return ConversationHandler.END

    try:
        booking = await sync_to_async(create_booking, thread_sensitive=True)(draft)
    except ValidationError as exc:
        context.user_data.pop("booking", None)
        detail = " ".join(exc.messages)
        await show(context,
            chat_id=update.effective_chat.id,
            text=pick(lang, f"बुकिंग नहीं बन सकी: {detail}", f"Could not create booking: {detail}"),
        )
        return ConversationHandler.END

    context.user_data.pop("booking", None)
    await show(context,
        chat_id=update.effective_chat.id,
        text=pick(
            lang,
            f"बुकिंग मिल गई! नंबर #{booking.pk}। ऑफिस मशीन तय करके आपको संदेश भेजेगा।",
            f"Booking received! Number #{booking.pk}. The office will assign a machine and send you a message.",
        ),
    )
    await show(context,
        chat_id=update.effective_chat.id,
        text=pick(lang, MENU_PROMPT_HI, MENU_PROMPT_EN),
        reply_markup=farmer_menu(lang),
    )
    return ConversationHandler.END


# Draft keys cleared to re-ask one field. _advance_booking then asks only for the
# missing step and returns to the summary, re-running the same checks as the first pass.
EDIT_FIELDS = {
    "mt": ("machine_type_id",),
    "vil": ("village_id",),
    "area": ("area_unit", "area_value"),
    "crop": ("crop", "crop_done", "from_voice"),
    "when": ("preferred_from", "preferred_to"),
}


async def change_booking(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    lang = farmer_language(context)
    if not context.user_data.get("booking"):
        return ConversationHandler.END
    rows = [
        [InlineKeyboardButton(pick(lang, hi, en), callback_data=f"book:edit:{key}")]
        for key, hi, en in (
            ("mt", "मशीन", "Equipment"),
            ("vil", "गाँव", "Village"),
            ("area", "क्षेत्रफल", "Area"),
            ("crop", "फसल", "Crop"),
            ("when", "तारीख", "Dates"),
        )
    ]
    rows.append([InlineKeyboardButton(pick(lang, "वापस सारांश पर", "Back to summary"), callback_data="book:edit:back")])
    await show(context,
        chat_id=update.effective_chat.id,
        text=pick(lang, "क्या बदलना है?", "What do you want to change?"),
        reply_markup=InlineKeyboardMarkup(rows),
    )
    return CONFIRM


async def edit_booking_field(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    draft = context.user_data.get("booking")
    if not draft:
        return ConversationHandler.END
    fields = EDIT_FIELDS.get(query.data.split(":")[2], ())
    if fields:
        # Back during an edit discards it and returns to the summary.
        draft["_snapshot"] = {k: v for k, v in draft.items() if k != "_snapshot"}
    for key in fields:
        draft.pop(key, None)
    return await _advance_booking(update.effective_chat.id, context, draft)


# Draft fields in the order the flow asks for them. Back drops the newest answered one and
# re-asks it. A voice draft that skipped the crop step also skips it when going back.
BACK_ORDER = (
    ("preferred_from", "preferred_to"),
    ("crop", "crop_done"),
    ("area_value",),
    ("area_unit",),
    ("village_id",),
    ("field_asked",),
    ("machine_type_id",),
)


async def back_booking(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Go back one step; from the first step return to the main menu."""
    await update.callback_query.answer()
    lang = farmer_language(context)
    chat_id = update.effective_chat.id
    draft = context.user_data.get("booking") or {}

    view = draft.pop("_view", None)
    if view == "districts":
        return await _prompt_village(chat_id, context, draft, lang)
    if view == "district_villages":
        return await _show_district_list(update, context)
    if view == "custom_date":
        return await _prompt_when(chat_id, context, lang)

    snapshot = draft.pop("_snapshot", None)
    if snapshot is not None:
        draft.clear()
        draft.update(snapshot)
        return await _advance_booking(chat_id, context, draft)

    for keys in BACK_ORDER:
        if any(key in draft for key in keys):
            for key in keys:
                draft.pop(key, None)
            return await _advance_booking(chat_id, context, draft)

    context.user_data.pop("booking", None)
    await show_menu(context, chat_id, lang)
    return ConversationHandler.END


async def cancel_booking(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if update.callback_query:
        await update.callback_query.answer()
    lang = farmer_language(context)
    context.user_data.pop("booking", None)
    if update.effective_chat:
        await show(context,
            chat_id=update.effective_chat.id,
            text=pick(lang, "बुकिंग प्रक्रिया रद्द कर दी गई।", "Booking cancelled."),
            reply_markup=farmer_menu(lang),
        )
    return ConversationHandler.END


async def escape_to_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.pop("booking", None)
    await start(update, context)
    return ConversationHandler.END


async def timeout_booking(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    lang = farmer_language(context)
    context.user_data.pop("booking", None)
    if update and update.effective_chat:
        await show(context,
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
    # A greeting is never an answer to a free-text step; the fallback below treats it like /start.
    private_text = filters.TEXT & ~filters.COMMAND & ~GREETING_FILTER & filters.ChatType.PRIVATE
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
            FIELD: [
                CallbackQueryHandler(choose_field, pattern=r"^book:field:(?:\d+|new)$"),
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
                CallbackQueryHandler(choose_crop, pattern=r"^book:crop:pick:\d+$"),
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
                CallbackQueryHandler(edit_booking_field, pattern=r"^book:edit:(?:mt|vil|area|crop|when|back)$"),
            ],
            ConversationHandler.TIMEOUT: [
                TypeHandler(Update, timeout_booking),
            ],
        },
        fallbacks=[
            CommandHandler(["start", "help"], escape_to_menu, filters=filters.ChatType.PRIVATE),
            MessageHandler(GREETING_FILTER, escape_to_menu),
            CommandHandler("cancel", cancel_booking, filters=filters.ChatType.PRIVATE),
            CallbackQueryHandler(cancel_booking, pattern=r"^book:cancel$"),
            CallbackQueryHandler(back_booking, pattern=r"^book:back$"),
        ],
        allow_reentry=True,
        conversation_timeout=timedelta(minutes=settings.BOT_CONVERSATION_TIMEOUT_MINUTES),
    )
