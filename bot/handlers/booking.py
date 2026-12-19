"""Farmer booking conversation: equipment → area → crop → date → summary.

The flow collects a booking draft only. Final submission is pending
integration with the bookings service (Member A); no Booking rows are
created here and no scheduling or area-conversion rules are duplicated.
"""

import re
from datetime import date as date_type, timedelta
from decimal import Decimal

from asgiref.sync import sync_to_async
from django.utils import timezone
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

from bookings.estimates import estimate_price
from bot.handlers.start import send_menu, start
from bot.language import pick
from bot.services import identity
from core.models import Farmer, MachineType

SELECT_TYPE, AREA, CROP, PICK_DATE, SUMMARY = range(5)

CANCEL = "book:cancel"

NOT_FARMER_HI = (
    "केवल जुड़े हुए किसान ही उपकरण बुक कर सकते हैं। "
    "पहले /start भेजें और अपना संपर्क साझा करें।"
)
NOT_FARMER_EN = (
    "Only linked farmers can book equipment. "
    "Send /start and share your contact first."
)

NO_EQUIPMENT_HI = "अभी कोई उपकरण उपलब्ध नहीं है। कृपया किराया स्टाफ़ से संपर्क करें।"
NO_EQUIPMENT_EN = "No equipment is available right now. Please contact our rental staff."

CHOOSE_TYPE_HI = "उपकरण चुनें:"
CHOOSE_TYPE_EN = "Choose equipment:"

AREA_PROMPT_HI = (
    "खेत: {field}\nकाम के लिए क्षेत्रफल दर्ज करें (एकड़ या बीघा), "
    "जैसे 2.5 एकड़ या 5 बीघा:"
)
AREA_PROMPT_EN = (
    "Field: {field}\nEnter the area for this job (acres or bigha), "
    "for example 2.5 acres or 5 bigha:"
)

AREA_ERROR_HI = "कृपया शून्य से अधिक मान्य क्षेत्रफल दर्ज करें, जैसे 2.5 एकड़ या 5 बीघा।"
AREA_ERROR_EN = (
    "Please enter a valid area greater than zero, "
    "for example 2.5 acres or 5 bigha."
)

CROP_PROMPT_HI = "यह काम किस फसल के लिए है?"
CROP_PROMPT_EN = "Which crop is this job for?"

CROP_ERROR_HI = "कृपया फसल का नाम दर्ज करें (अधिकतम 100 अक्षर)।"
CROP_ERROR_EN = "Please enter a crop name (up to 100 characters)."

DATE_PROMPT_HI = "पसंदीदा तारीख चुनें:"
DATE_PROMPT_EN = "Choose the preferred date:"

DATE_ERROR_HI = (
    "कृपया आज या कल पर टैप करें, या 25-12-2026 जैसी तारीख टाइप करें "
    "(आज या उसके बाद की)।"
)
DATE_ERROR_EN = (
    "Please tap Today or Tomorrow, or type a date like 25-12-2026 "
    "(today or later)."
)

CANCEL_HI = "रद्द करें"
CANCEL_EN = "Cancel"
BACK_HI = "वापस"
BACK_EN = "Back"
CONFIRM_HI = "बुकिंग पक्की करें"
CONFIRM_EN = "Confirm Booking"

PENDING_HI = (
    "आपकी बुकिंग का विवरण तैयार है। अंतिम ऑनलाइन जमा हमारी बुकिंग प्रणाली से "
    "जोड़ा जा रहा है — हमारा स्टाफ़ जल्द ही आपका अनुरोध पुष्टि करेगा।"
)
PENDING_EN = (
    "Your booking details are ready. Final online submission is being "
    "connected to our booking system — our staff will confirm your request "
    "shortly."
)

AREA_PATTERN = re.compile(r"[0-9]+(?:\.[0-9]+)?")
DATE_FORMATS = ("%d-%m-%Y", "%Y-%m-%d", "%d/%m/%Y")

UNIT_EN = {"HOUR": "hour", "ACRE": "acre", "DAY": "day"}
UNIT_HI = {"HOUR": "घंटा", "ACRE": "एकड़", "DAY": "दिन"}


# --- database helpers (sync, run off the event loop) ------------------------


def _machine_types() -> list[dict]:
    return list(
        MachineType.objects.order_by("name").values(
            "id", "name", "billing_unit", "rate"
        )
    )


def _farmer_field(farmer_id: int) -> str:
    farmer = Farmer.objects.select_related("village__district").get(pk=farmer_id)
    return f"{farmer.village.name}, {farmer.village.district.name}"


async def get_machine_types() -> list[dict]:
    return await sync_to_async(_machine_types, thread_sensitive=True)()


async def get_farmer_field(farmer_id: int) -> str:
    return await sync_to_async(_farmer_field, thread_sensitive=True)(farmer_id)


# --- parsing ----------------------------------------------------------------


def parse_area(text: str) -> tuple[Decimal, str] | None:
    match = AREA_PATTERN.search(text)
    if match is None:
        return None
    value = Decimal(match.group(0))
    if value <= 0:
        return None
    lowered = text.lower()
    unit = "BIGHA" if ("bigha" in lowered or "बीघ" in text) else "ACRE"
    return (value, unit)


def parse_date(text: str) -> date_type | None:
    for fmt in DATE_FORMATS:
        try:
            parsed = date_type.strptime(text.strip(), fmt)
        except ValueError:
            continue
        if parsed >= timezone.localdate():
            return parsed
        return None
    return None


# --- prompts ----------------------------------------------------------------


def _cancel_button(language: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(pick(language, CANCEL_HI, CANCEL_EN), callback_data=CANCEL)


def _draft(context: ContextTypes.DEFAULT_TYPE) -> dict | None:
    return context.user_data.get("booking")


async def show_types(context, chat_id: int, draft: dict) -> None:
    language = draft["lang"]
    rows = [
        [
            InlineKeyboardButton(
                item["name"], callback_data=f"book:bt:{item['id']}"
            )
        ]
        for item in draft["types"]
    ]
    rows.append([_cancel_button(language)])
    await context.bot.send_message(
        chat_id=chat_id,
        text=pick(language, CHOOSE_TYPE_HI, CHOOSE_TYPE_EN),
        reply_markup=InlineKeyboardMarkup(rows),
    )


async def prompt_area(context, chat_id: int, draft: dict) -> None:
    language = draft["lang"]
    template = pick(language, AREA_PROMPT_HI, AREA_PROMPT_EN)
    await context.bot.send_message(
        chat_id=chat_id, text=template.format(field=draft["field"])
    )


async def prompt_crop(context, chat_id: int, draft: dict) -> None:
    language = draft["lang"]
    await context.bot.send_message(
        chat_id=chat_id, text=pick(language, CROP_PROMPT_HI, CROP_PROMPT_EN)
    )


async def prompt_date(context, chat_id: int, draft: dict) -> None:
    language = draft["lang"]
    rows = [
        [
            InlineKeyboardButton(
                pick(language, "आज", "Today"), callback_data="book:date:0"
            ),
            InlineKeyboardButton(
                pick(language, "कल", "Tomorrow"), callback_data="book:date:1"
            ),
        ],
        [_cancel_button(language)],
    ]
    await context.bot.send_message(
        chat_id=chat_id,
        text=pick(language, DATE_PROMPT_HI, DATE_PROMPT_EN),
        reply_markup=InlineKeyboardMarkup(rows),
    )


def estimate_text(draft: dict, language: str) -> str:
    item = draft["type"]
    machine = MachineType(billing_unit=item["billing_unit"], rate=item["rate"])
    acres = (
        draft["area_value"]
        if item["billing_unit"] == MachineType.BillingUnit.ACRE
        else None
    )
    estimate = estimate_price(
        machine,
        acres=acres,
        preferred_from=draft["preferred_date"],
        preferred_to=draft["preferred_date"],
    )
    if estimate is None:
        return "—"
    unit = pick(language, UNIT_HI[item["billing_unit"]], UNIT_EN[item["billing_unit"]])
    rate = estimate["rate"]
    if estimate["total"] is not None:
        return f"₹{estimate['total']} (₹{rate} × {estimate['quantity']} {unit})"
    return f"₹{rate} {pick(language, 'प्रति', 'per')} {unit}"


async def show_summary(context, chat_id: int, draft: dict) -> None:
    language = draft["lang"]
    unit = pick(
        language,
        {"ACRE": "एकड़", "BIGHA": "बीघा"}[draft["area_unit"]],
        {"ACRE": "acre", "BIGHA": "bigha"}[draft["area_unit"]],
    )
    lines = [
        f"{pick(language, 'उपकरण', 'Equipment')}: {draft['type']['name']}",
        f"{pick(language, 'खेत', 'Field')}: {draft['field']}",
        f"{pick(language, 'फसल', 'Crop')}: {draft['crop']}",
        f"{pick(language, 'क्षेत्रफल', 'Area')}: {draft['area_value']} {unit}",
        f"{pick(language, 'तारीख', 'Date')}: {draft['preferred_date'].strftime('%d-%m-%Y')}",
        f"{pick(language, 'अनुमानित लागत', 'Estimated cost')}: "
        f"{estimate_text(draft, language)}",
    ]
    rows = [
        [
            InlineKeyboardButton(
                pick(language, CONFIRM_HI, CONFIRM_EN), callback_data="book:confirm"
            ),
            InlineKeyboardButton(
                pick(language, BACK_HI, BACK_EN), callback_data="book:back"
            ),
            _cancel_button(language),
        ]
    ]
    await context.bot.send_message(
        chat_id=chat_id,
        text="\n".join(lines),
        reply_markup=InlineKeyboardMarkup(rows),
    )


async def end_with_menu(context, chat_id: int, draft: dict | None) -> None:
    language = (draft or {}).get("lang") or context.user_data.get("lang")
    context.user_data.pop("booking", None)
    await send_menu(context, chat_id, "farmer", language)


# --- handlers ---------------------------------------------------------------


async def start_booking(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    chat_id = update.effective_chat.id
    user = update.effective_user
    telegram_language = user.language_code if user else None

    account = await identity.get_linked_account(chat_id)
    if account is None or account[0] != "farmer":
        language = context.user_data.get("lang_explicit") or telegram_language
        await context.bot.send_message(
            chat_id=chat_id, text=pick(language, NOT_FARMER_HI, NOT_FARMER_EN)
        )
        return ConversationHandler.END

    _, record = account
    language = (
        context.user_data.get("lang_explicit")
        or record.preferred_language
        or telegram_language
    )
    types = await get_machine_types()
    if not types:
        await context.bot.send_message(
            chat_id=chat_id, text=pick(language, NO_EQUIPMENT_HI, NO_EQUIPMENT_EN)
        )
        return ConversationHandler.END

    draft = {
        "lang": language,
        "types": types,
        "field": await get_farmer_field(record.pk),
        "history": [],
    }
    context.user_data["booking"] = draft
    await show_types(context, chat_id, draft)
    return SELECT_TYPE


async def pick_type(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    draft = _draft(context)
    if draft is None:
        return ConversationHandler.END
    try:
        type_id = int(query.data.split(":")[2])
    except (IndexError, ValueError):
        return SELECT_TYPE
    match = next((item for item in draft["types"] if item["id"] == type_id), None)
    if match is None:
        return SELECT_TYPE

    draft["type"] = match
    draft["history"].append(SELECT_TYPE)
    await prompt_area(context, update.effective_chat.id, draft)
    return AREA


async def receive_area(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    draft = _draft(context)
    if draft is None:
        return ConversationHandler.END
    parsed = parse_area(update.effective_message.text or "")
    if parsed is None:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(draft["lang"], AREA_ERROR_HI, AREA_ERROR_EN),
        )
        return AREA
    draft["area_value"], draft["area_unit"] = parsed
    draft["history"].append(AREA)
    await prompt_crop(context, update.effective_chat.id, draft)
    return CROP


async def receive_crop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    draft = _draft(context)
    if draft is None:
        return ConversationHandler.END
    crop = (update.effective_message.text or "").strip()
    if not crop or len(crop) > 100:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(draft["lang"], CROP_ERROR_HI, CROP_ERROR_EN),
        )
        return CROP
    draft["crop"] = crop
    draft["history"].append(CROP)
    await prompt_date(context, update.effective_chat.id, draft)
    return PICK_DATE


async def _accept_date(update, context, draft, chosen: date_type | None) -> int:
    if chosen is None:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(draft["lang"], DATE_ERROR_HI, DATE_ERROR_EN),
        )
        return PICK_DATE
    draft["preferred_date"] = chosen
    draft["history"].append(PICK_DATE)
    await show_summary(context, update.effective_chat.id, draft)
    return SUMMARY


async def pick_date(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    draft = _draft(context)
    if draft is None:
        return ConversationHandler.END
    which = query.data.split(":")[2]
    if which not in ("0", "1"):
        return PICK_DATE
    chosen = timezone.localdate() + timedelta(days=int(which))
    return await _accept_date(update, context, draft, chosen)


async def receive_date_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    draft = _draft(context)
    if draft is None:
        return ConversationHandler.END
    return await _accept_date(update, context, draft, parse_date(
        update.effective_message.text or ""
    ))


async def cancel_booking(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    await end_with_menu(context, update.effective_chat.id, _draft(context))
    return ConversationHandler.END


async def summary_action(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    draft = _draft(context)
    if draft is None:
        return ConversationHandler.END
    chat_id = update.effective_chat.id

    if query.data == "book:cancel":
        await end_with_menu(context, chat_id, draft)
        return ConversationHandler.END

    if query.data == "book:confirm":
        # Draft-only submission: final integration with the bookings
        # service is pending. No Booking row is created here.
        context.user_data.pop("booking", None)
        await context.bot.send_message(
            chat_id=chat_id, text=pick(draft["lang"], PENDING_HI, PENDING_EN)
        )
        await send_menu(context, chat_id, "farmer", draft["lang"])
        return ConversationHandler.END

    # book:back — return to the previous step.
    history = draft.get("history") or []
    if not history:
        await show_types(context, chat_id, draft)
        return SELECT_TYPE
    previous = history.pop()
    if previous == AREA:
        await prompt_area(context, chat_id, draft)
        return AREA
    if previous == CROP:
        await prompt_crop(context, chat_id, draft)
        return CROP
    if previous == PICK_DATE:
        await prompt_date(context, chat_id, draft)
        return PICK_DATE
    await show_types(context, chat_id, draft)
    return SELECT_TYPE


async def escape_to_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.pop("booking", None)
    await start(update, context)
    return ConversationHandler.END


def booking_conversation() -> ConversationHandler:
    return ConversationHandler(
        entry_points=[
            CallbackQueryHandler(start_booking, pattern="^book:start$")
        ],
        states={
            SELECT_TYPE: [
                CallbackQueryHandler(start_booking, pattern="^book:start$"),
                CallbackQueryHandler(pick_type, pattern="^book:bt:"),
                CallbackQueryHandler(cancel_booking, pattern=f"^{CANCEL}$"),
            ],
            AREA: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_area),
                CallbackQueryHandler(cancel_booking, pattern=f"^{CANCEL}$"),
            ],
            CROP: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_crop),
                CallbackQueryHandler(cancel_booking, pattern=f"^{CANCEL}$"),
            ],
            PICK_DATE: [
                CallbackQueryHandler(pick_date, pattern="^book:date:"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_date_text),
                CallbackQueryHandler(cancel_booking, pattern=f"^{CANCEL}$"),
            ],
            SUMMARY: [
                CallbackQueryHandler(
                    summary_action, pattern="^book:(confirm|back|cancel)$"
                ),
            ],
        },
        fallbacks=[CommandHandler(["start", "help"], escape_to_menu)],
        conversation_timeout=1800,
    )
