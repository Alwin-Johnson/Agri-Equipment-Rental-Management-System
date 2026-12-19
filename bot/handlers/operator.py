"""Operator bot flows (Today's Jobs, Start/Complete Job, Report Breakdown) and farmer job confirmation."""

import logging
import re
from datetime import datetime, time, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.backends.postgresql.psycopg_any import DateTimeTZRange
from django.db.models import DateTimeField, Func, Q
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

from ai.ai import AIUnavailable, read_hour_meter
from billing.models import Bill
from billing.services import create_bill_for_job
from bookings.models import Assignment, Booking
from bot.handlers.booking import _require_linked_farmer, parse_area_number
from bot.handlers.start import CONTACT_REQUEST_EN, CONTACT_REQUEST_HI, start
from bot.keyboards import cancel_button, job_confirmation_keyboard, share_contact_keyboard
from bot.language import is_hindi, pick
from bot.services import identity
from core.models import Machine, Operator
from dashboard.templatetags.ks import inr
from notifications.messages import job_completed
from notifications.service import notify
from operations.models import Job
from operations.services import complete_job, report_breakdown, start_job

logger = logging.getLogger(__name__)

START_PICK, START_METER, START_CONFIRM_PHOTO = range(3)
COMP_PICK, COMP_METER, COMP_CONFIRM_PHOTO, COMP_ACRES, COMP_CONFIRM = range(5)
BD_PICK, BD_DESC, BD_CONFIRM = range(3)

_DEVANAGARI_DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")


def _fmt_decimal(value: Decimal) -> str:
    text = f"{Decimal(value):.2f}".rstrip("0").rstrip(".")
    return text or "0"


def parse_meter_reading(raw: str | None) -> Decimal | None:
    """Parse a non-negative hour-meter reading from ASCII/Devanagari digits."""
    if not raw:
        return None
    normalized = raw.strip().translate(_DEVANAGARI_DIGITS).replace(",", ".")
    if not re.fullmatch(r"\d+(?:\.\d+)?", normalized):
        return None
    try:
        value = Decimal(normalized)
    except InvalidOperation:
        return None
    if not value.is_finite() or value < 0:
        return None
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _op_cancel_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[cancel_button(lang, "op:cancel")]])


def _yes_no_keyboard(prefix: str, lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(pick(lang, "हाँ", "Yes"), callback_data=f"{prefix}:yes"),
            InlineKeyboardButton(pick(lang, "नहीं", "No"), callback_data=f"{prefix}:no"),
        ],
        [cancel_button(lang, "op:cancel")],
    ])


def _operator_lang(context: ContextTypes.DEFAULT_TYPE) -> str:
    return context.user_data.get("lang_explicit") or context.user_data.get("lang") or "hi"


async def _require_linked_operator(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> Operator | None:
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
        return None
    if account[0] != "operator":
        lang = context.user_data.get("lang") or telegram_language or "hi"
        await context.bot.send_message(
            chat_id=chat_id,
            text=pick(
                lang,
                "यह विकल्प केवल ऑपरेटर के लिए है।",
                "This option is only for operators.",
            ),
        )
        return None
    context.user_data["lang"] = (
        context.user_data.get("lang_explicit") or context.user_data.get("lang") or telegram_language or "hi"
    )
    return account[1]


def _today_ist_bounds():
    tz = timezone.get_default_timezone()
    today = timezone.localdate(timezone.now(), tz)
    start_dt = datetime.combine(today, time.min, tzinfo=tz)
    end_dt = datetime.combine(today + timedelta(days=1), time.min, tzinfo=tz)
    return tz, start_dt, end_dt


def _format_slot_range(slot, tz) -> str:
    if not slot or not slot.lower or not slot.upper:
        return "—"
    s = timezone.localtime(slot.lower, tz)
    e = timezone.localtime(slot.upper, tz)
    if s.date() == e.date():
        return f"{s:%H:%M}–{e:%H:%M}"
    return f"{s:%d/%m %H:%M}–{e:%d/%m %H:%M}"


def _todays_jobs_sync(operator_id: int) -> list[dict]:
    tz, start_dt, end_dt = _today_ist_bounds()
    assignments = (
        Assignment.objects.filter(
            operator_id=operator_id,
            is_active=True,
            slot__overlap=DateTimeTZRange(start_dt, end_dt),
        )
        .select_related("booking__farmer", "booking__village", "machine", "job")
        .order_by(
            Func("slot", function="lower", output_field=DateTimeField()).asc(nulls_first=True),
            "pk",
        )
    )
    rows = []
    for assignment in assignments:
        try:
            job = assignment.job
        except Job.DoesNotExist:
            job = None
        if job is None or job.started_at is None:
            state_hi, state_en = "शुरू नहीं हुआ", "Not started"
        elif job.ended_at is None:
            started_str = timezone.localtime(job.started_at, tz).strftime("%H:%M")
            state_hi, state_en = f"शुरू {started_str}", f"Started at {started_str}"
        else:
            state_hi, state_en = "पूरा हुआ", "Done"
        booking = assignment.booking
        rows.append({
            "time_range": _format_slot_range(assignment.slot, tz),
            "farmer_name": booking.farmer.name,
            "farmer_phone": booking.farmer.phone,
            "village": booking.village.name,
            "machine": assignment.machine.name,
            "acres": _fmt_decimal(booking.area_acres),
            "state_hi": state_hi,
            "state_en": state_en,
        })
    return rows


async def show_todays_jobs(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """List this operator's active assignments overlapping today (IST)."""
    operator = await _require_linked_operator(update, context)
    if operator is None:
        return
    lang = _operator_lang(context)
    rows = await sync_to_async(_todays_jobs_sync, thread_sensitive=True)(operator.pk)
    if not rows:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(lang, "आज कोई काम नहीं", "No jobs today"),
        )
        return

    hindi = is_hindi(lang)
    lines = [pick(lang, "आज के काम:", "Today's jobs:")]
    for row in rows:
        if hindi:
            lines.append(
                f"• {row['time_range']} | {row['machine']} | {row['village']}\n"
                f"  किसान: {row['farmer_name']} ({row['farmer_phone']}) | {row['acres']} एकड़ | {row['state_hi']}"
            )
        else:
            lines.append(
                f"• {row['time_range']} | {row['machine']} | {row['village']}\n"
                f"  Farmer: {row['farmer_name']} ({row['farmer_phone']}) | {row['acres']} acres | {row['state_en']}"
            )
    await context.bot.send_message(chat_id=update.effective_chat.id, text="\n".join(lines))


# --- Start Job ---------------------------------------------------------------


def _startable_assignments_sync(operator_id: int) -> list[dict]:
    tz, start_dt, end_dt = _today_ist_bounds()
    assignments = (
        Assignment.objects.filter(
            operator_id=operator_id,
            is_active=True,
            slot__overlap=DateTimeTZRange(start_dt, end_dt),
            booking__status=Booking.Status.SCHEDULED,
        )
        .filter(Q(job__isnull=True) | Q(job__started_at__isnull=True))
        .select_related("booking__farmer", "booking__village", "machine")
        .order_by(
            Func("slot", function="lower", output_field=DateTimeField()).asc(nulls_first=True),
            "pk",
        )
    )
    return [
        {
            "id": a.pk,
            "label": f"{_format_slot_range(a.slot, tz)} · {a.booking.farmer.name} · {a.machine.name}",
        }
        for a in assignments
    ]


def _verify_startable_assignment_sync(operator_id: int, assignment_id: int) -> Assignment | None:
    return (
        Assignment.objects.filter(
            pk=assignment_id,
            operator_id=operator_id,
            is_active=True,
            booking__status=Booking.Status.SCHEDULED,
        )
        .filter(Q(job__isnull=True) | Q(job__started_at__isnull=True))
        .select_related("booking__farmer", "machine")
        .first()
    )


def _execute_start_job_sync(
    operator_id: int, assignment_id: int, reading: Decimal, photo: bytes | None
) -> tuple[Job, str, str]:
    assignment = Assignment.objects.filter(pk=assignment_id, operator_id=operator_id).select_related(
        "booking__farmer", "machine"
    ).first()
    if assignment is None:
        raise ValidationError("You can only start your own assigned job.")
    job = start_job(assignment, reading, photo=photo)
    return job, assignment.machine.name, assignment.booking.farmer.name


async def _download_and_read_meter(update: Update) -> tuple[bytes | None, Decimal | None]:
    try:
        photo_size = update.effective_message.photo[-1]
        tg_file = await photo_size.get_file()
        data = bytes(await tg_file.download_as_bytearray())
    except Exception as exc:
        logger.warning("Photo download failed: %s", type(exc).__name__)
        return None, None
    try:
        reading = await sync_to_async(read_hour_meter, thread_sensitive=True)(data)
    except (AIUnavailable, Exception) as exc:
        logger.warning("Hour meter OCR failed: %s", type(exc).__name__)
        return data, None
    return data, reading


async def start_job_entry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()

    operator = await _require_linked_operator(update, context)
    if operator is None:
        return ConversationHandler.END
    lang = _operator_lang(context)
    items = await sync_to_async(_startable_assignments_sync, thread_sensitive=True)(operator.pk)
    if not items:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(
                lang,
                "शुरू करने के लिए आज कोई तय काम नहीं है।",
                "No scheduled jobs to start today.",
            ),
        )
        return ConversationHandler.END

    context.user_data["op_start"] = {"operator_id": operator.pk}
    rows = [
        [InlineKeyboardButton(item["label"], callback_data=f"op:start:{item['id']}")]
        for item in items
    ]
    rows.append([cancel_button(lang, "op:cancel")])
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=pick(lang, "शुरू करने के लिए काम चुनें:", "Choose a job to start:"),
        reply_markup=InlineKeyboardMarkup(rows),
    )
    return START_PICK


async def start_pick_assignment(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    lang = _operator_lang(context)
    operator = await _require_linked_operator(update, context)
    if operator is None:
        context.user_data.pop("op_start", None)
        return ConversationHandler.END

    assignment_id = int(query.data.split(":")[2])
    assignment = await sync_to_async(_verify_startable_assignment_sync, thread_sensitive=True)(
        operator.pk, assignment_id
    )
    if assignment is None:
        context.user_data.pop("op_start", None)
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(
                lang,
                "यह काम शुरू नहीं किया जा सकता।",
                "This job cannot be started.",
            ),
        )
        return ConversationHandler.END

    context.user_data["op_start"] = {
        "operator_id": operator.pk,
        "assignment_id": assignment.pk,
    }
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=pick(
            lang,
            "शुरुआती ऑवर-मीटर की फोटो भेजें या नंबर लिखें (जैसे 457.3):",
            "Send a photo of the start hour-meter or type the reading (for example 457.3):",
        ),
        reply_markup=_op_cancel_keyboard(lang),
    )
    return START_METER


async def _finish_start_job(
    chat_id: int, context: ContextTypes.DEFAULT_TYPE, draft: dict, reading: Decimal
) -> int:
    lang = _operator_lang(context)
    try:
        job, machine_name, farmer_name = await sync_to_async(
            _execute_start_job_sync, thread_sensitive=True
        )(draft["operator_id"], draft["assignment_id"], reading, draft.get("photo"))
    except ValidationError as exc:
        context.user_data.pop("op_start", None)
        detail = " ".join(exc.messages)
        await context.bot.send_message(
            chat_id=chat_id,
            text=pick(lang, f"काम शुरू नहीं हो सका: {detail}", f"Could not start job: {detail}"),
        )
        return ConversationHandler.END

    context.user_data.pop("op_start", None)
    reading_str = _fmt_decimal(job.start_hour_meter)
    await context.bot.send_message(
        chat_id=chat_id,
        text=pick(
            lang,
            f"काम शुरू हो गया! {machine_name} ({farmer_name}) · शुरुआती मीटर: {reading_str}",
            f"Job started! {machine_name} ({farmer_name}) · Start meter: {reading_str}",
        ),
    )
    return ConversationHandler.END


async def start_receive_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    lang = _operator_lang(context)
    draft = context.user_data.get("op_start")
    if not draft or "assignment_id" not in draft:
        return ConversationHandler.END

    photo_bytes, reading = await _download_and_read_meter(update)
    if photo_bytes is not None:
        draft["photo"] = photo_bytes

    if reading is None or reading < 0:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(
                lang,
                "फोटो से नंबर नहीं पढ़ा जा सका। कृपया मीटर रीडिंग लिखें:",
                "Could not read the meter from the photo. Please type the reading:",
            ),
            reply_markup=_op_cancel_keyboard(lang),
        )
        return START_METER

    reading_str = _fmt_decimal(reading)
    draft["reading"] = str(reading)
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=pick(lang, f"{reading_str} सही है?", f"Is {reading_str} right?"),
        reply_markup=_yes_no_keyboard("op:start_ok", lang),
    )
    return START_CONFIRM_PHOTO


async def start_confirm_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    lang = _operator_lang(context)
    draft = context.user_data.get("op_start")
    if not draft or "assignment_id" not in draft:
        return ConversationHandler.END

    choice = query.data.split(":")[2]
    if choice == "no":
        draft.pop("reading", None)
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(
                lang,
                "कृपया सही मीटर रीडिंग लिखें (या दूसरी फोटो भेजें):",
                "Please type the correct meter reading (or send another photo):",
            ),
            reply_markup=_op_cancel_keyboard(lang),
        )
        return START_METER

    reading = Decimal(draft["reading"])
    return await _finish_start_job(update.effective_chat.id, context, draft, reading)


async def start_receive_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    lang = _operator_lang(context)
    draft = context.user_data.get("op_start")
    if not draft or "assignment_id" not in draft:
        return ConversationHandler.END

    reading = parse_meter_reading(update.effective_message.text)
    if reading is None:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(
                lang,
                "कृपया सही मीटर नंबर लिखें (जैसे 457.3):",
                "Please enter a valid meter reading (for example 457.3):",
            ),
            reply_markup=_op_cancel_keyboard(lang),
        )
        return START_METER

    return await _finish_start_job(update.effective_chat.id, context, draft, reading)


# --- Complete Job ------------------------------------------------------------


def _completable_jobs_sync(operator_id: int) -> list[dict]:
    jobs = (
        Job.objects.filter(
            assignment__operator_id=operator_id,
            assignment__is_active=True,
            started_at__isnull=False,
            ended_at__isnull=True,
            assignment__booking__status=Booking.Status.IN_PROGRESS,
        )
        .select_related("assignment__booking__farmer", "assignment__booking__village", "assignment__machine")
        .order_by("started_at", "pk")
    )
    return [
        {
            "id": j.pk,
            "label": (
                f"{j.assignment.machine.name} · {j.assignment.booking.farmer.name}"
                f" ({j.assignment.booking.village.name})"
            ),
        }
        for j in jobs
    ]


def _verify_completable_job_sync(operator_id: int, job_id: int) -> dict | None:
    job = (
        Job.objects.filter(
            pk=job_id,
            assignment__operator_id=operator_id,
            assignment__is_active=True,
            started_at__isnull=False,
            ended_at__isnull=True,
            assignment__booking__status=Booking.Status.IN_PROGRESS,
        )
        .select_related("assignment__booking__farmer", "assignment__booking__village", "assignment__machine")
        .first()
    )
    if job is None:
        return None
    booking = job.assignment.booking
    return {
        "job_id": job.pk,
        "start_reading": str(job.start_hour_meter),
        "booked_acres": str(booking.area_acres),
        "machine_name": job.assignment.machine.name,
        "farmer_name": booking.farmer.name,
        "village_name": booking.village.name,
    }


def _complete_job_and_bill_sync(
    operator_id: int, draft: dict
) -> tuple[Job, Bill]:
    with transaction.atomic():
        job = (
            Job.objects.select_for_update()
            .select_related("assignment__booking__farmer", "assignment__booking__machine_type")
            .filter(pk=draft["job_id"], assignment__operator_id=operator_id)
            .first()
        )
        if job is None:
            raise ValidationError("You can only complete your own job.")
        completed = complete_job(
            job,
            Decimal(draft["end_reading"]),
            Decimal(draft["acres"]),
            photo=draft.get("photo"),
        )
        bill = create_bill_for_job(completed)
        # Ensure farmer & machine_type are accessible after leaving sync block.
        _ = completed.assignment.booking.farmer
        _ = completed.assignment.booking.machine_type
        return completed, bill


async def complete_job_entry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()

    operator = await _require_linked_operator(update, context)
    if operator is None:
        return ConversationHandler.END
    lang = _operator_lang(context)
    items = await sync_to_async(_completable_jobs_sync, thread_sensitive=True)(operator.pk)
    if not items:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(
                lang,
                "पूरा करने के लिए कोई चल रहा काम नहीं है।",
                "No started jobs to complete.",
            ),
        )
        return ConversationHandler.END

    context.user_data["op_complete"] = {"operator_id": operator.pk}
    rows = [
        [InlineKeyboardButton(item["label"], callback_data=f"op:comp:{item['id']}")]
        for item in items
    ]
    rows.append([cancel_button(lang, "op:cancel")])
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=pick(lang, "पूरा करने के लिए काम चुनें:", "Choose a job to complete:"),
        reply_markup=InlineKeyboardMarkup(rows),
    )
    return COMP_PICK


async def complete_pick_job(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    lang = _operator_lang(context)
    operator = await _require_linked_operator(update, context)
    if operator is None:
        context.user_data.pop("op_complete", None)
        return ConversationHandler.END

    job_id = int(query.data.split(":")[2])
    info = await sync_to_async(_verify_completable_job_sync, thread_sensitive=True)(
        operator.pk, job_id
    )
    if info is None:
        context.user_data.pop("op_complete", None)
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(lang, "यह काम पूरा नहीं किया जा सकता।", "This job cannot be completed."),
        )
        return ConversationHandler.END

    context.user_data["op_complete"] = {"operator_id": operator.pk, **info}
    start_str = _fmt_decimal(Decimal(info["start_reading"]))
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=pick(
            lang,
            f"अंतिम ऑवर-मीटर की फोटो भेजें या नंबर लिखें (शुरुआती रीडिंग: {start_str}):",
            f"Send a photo of the end hour-meter or type the reading (start reading: {start_str}):",
        ),
        reply_markup=_op_cancel_keyboard(lang),
    )
    return COMP_METER


async def _prompt_acres_covered(
    chat_id: int, context: ContextTypes.DEFAULT_TYPE, draft: dict
) -> int:
    lang = _operator_lang(context)
    booked_str = _fmt_decimal(Decimal(draft["booked_acres"]))
    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                pick(lang, f"बुकिंग जितना ({booked_str} एकड़)", f"Same as booked ({booked_str} acres)"),
                callback_data="op:comp_acres:booked",
            )
        ],
        [cancel_button(lang, "op:cancel")],
    ])
    await context.bot.send_message(
        chat_id=chat_id,
        text=pick(
            lang,
            "कितने एकड़ में काम हुआ? नीचे चुनें या नंबर लिखें:",
            "How many acres were covered? Tap below or type a number:",
        ),
        reply_markup=keyboard,
    )
    return COMP_ACRES


async def complete_receive_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    lang = _operator_lang(context)
    draft = context.user_data.get("op_complete")
    if not draft or "job_id" not in draft:
        return ConversationHandler.END

    photo_bytes, reading = await _download_and_read_meter(update)
    if photo_bytes is not None:
        draft["photo"] = photo_bytes

    if reading is None or reading < 0:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(
                lang,
                "फोटो से नंबर नहीं पढ़ा जा सका। कृपया अंतिम मीटर रीडिंग लिखें:",
                "Could not read the meter from the photo. Please type the end reading:",
            ),
            reply_markup=_op_cancel_keyboard(lang),
        )
        return COMP_METER

    start_val = Decimal(draft["start_reading"])
    if reading < start_val:
        start_str = _fmt_decimal(start_val)
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(
                lang,
                f"रीडिंग शुरुआती रीडिंग ({start_str}) से कम नहीं हो सकती। कृपया सही रीडिंग लिखें:",
                f"End reading cannot be less than the start reading ({start_str}). Please type the reading:",
            ),
            reply_markup=_op_cancel_keyboard(lang),
        )
        return COMP_METER

    reading_str = _fmt_decimal(reading)
    draft["reading"] = str(reading)
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=pick(lang, f"{reading_str} सही है?", f"Is {reading_str} right?"),
        reply_markup=_yes_no_keyboard("op:comp_ok", lang),
    )
    return COMP_CONFIRM_PHOTO


async def complete_confirm_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    lang = _operator_lang(context)
    draft = context.user_data.get("op_complete")
    if not draft or "job_id" not in draft:
        return ConversationHandler.END

    choice = query.data.split(":")[2]
    if choice == "no":
        draft.pop("reading", None)
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(
                lang,
                "कृपया सही अंतिम मीटर रीडिंग लिखें (या दूसरी फोटो भेजें):",
                "Please type the correct end meter reading (or send another photo):",
            ),
            reply_markup=_op_cancel_keyboard(lang),
        )
        return COMP_METER

    draft["end_reading"] = draft["reading"]
    return await _prompt_acres_covered(update.effective_chat.id, context, draft)


async def complete_receive_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    lang = _operator_lang(context)
    draft = context.user_data.get("op_complete")
    if not draft or "job_id" not in draft:
        return ConversationHandler.END

    reading = parse_meter_reading(update.effective_message.text)
    if reading is None:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(
                lang,
                "कृपया सही मीटर नंबर लिखें (जैसे 460.5):",
                "Please enter a valid meter reading (for example 460.5):",
            ),
            reply_markup=_op_cancel_keyboard(lang),
        )
        return COMP_METER

    start_val = Decimal(draft["start_reading"])
    if reading < start_val:
        start_str = _fmt_decimal(start_val)
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(
                lang,
                f"अंतिम रीडिंग शुरुआती रीडिंग ({start_str}) से कम नहीं हो सकती। फिर से लिखें:",
                f"End reading must be at least the start reading ({start_str}). Please enter again:",
            ),
            reply_markup=_op_cancel_keyboard(lang),
        )
        return COMP_METER

    draft["end_reading"] = str(reading)
    return await _prompt_acres_covered(update.effective_chat.id, context, draft)


async def _show_complete_summary(
    chat_id: int, context: ContextTypes.DEFAULT_TYPE, draft: dict
) -> int:
    lang = _operator_lang(context)
    hours = Decimal(draft["end_reading"]) - Decimal(draft["start_reading"])
    hours_str = _fmt_decimal(hours)
    acres_str = _fmt_decimal(Decimal(draft["acres"]))
    summary_hi = (
        f"कृपया काम का विवरण जांचें:\n"
        f"मशीन: {draft['machine_name']}\n"
        f"किसान: {draft['farmer_name']} ({draft['village_name']})\n"
        f"मीटर: {_fmt_decimal(Decimal(draft['start_reading']))} → {_fmt_decimal(Decimal(draft['end_reading']))} ({hours_str} घंटे)\n"
        f"क्षेत्रफल: {acres_str} एकड़"
    )
    summary_en = (
        f"Please confirm job completion:\n"
        f"Machine: {draft['machine_name']}\n"
        f"Farmer: {draft['farmer_name']} ({draft['village_name']})\n"
        f"Meter: {_fmt_decimal(Decimal(draft['start_reading']))} → {_fmt_decimal(Decimal(draft['end_reading']))} ({hours_str} hrs)\n"
        f"Area: {acres_str} acres"
    )
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton(pick(lang, "हाँ, पूरा करें", "Yes, complete"), callback_data="op:comp_confirm")],
        [cancel_button(lang, "op:cancel")],
    ])
    await context.bot.send_message(
        chat_id=chat_id,
        text=pick(lang, summary_hi, summary_en),
        reply_markup=keyboard,
    )
    return COMP_CONFIRM


async def complete_same_acres(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    draft = context.user_data.get("op_complete")
    if not draft or "end_reading" not in draft:
        return ConversationHandler.END

    draft["acres"] = draft["booked_acres"]
    return await _show_complete_summary(update.effective_chat.id, context, draft)


async def complete_receive_acres(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    lang = _operator_lang(context)
    draft = context.user_data.get("op_complete")
    if not draft or "end_reading" not in draft:
        return ConversationHandler.END

    acres = parse_area_number(update.effective_message.text)
    if acres is None:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(
                lang,
                "कृपया 0 से बड़ा सही क्षेत्रफल लिखें (जैसे 2.5):",
                "Please enter a valid area greater than 0 (for example 2.5):",
            ),
            reply_markup=_op_cancel_keyboard(lang),
        )
        return COMP_ACRES

    draft["acres"] = str(acres)
    return await _show_complete_summary(update.effective_chat.id, context, draft)


async def complete_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    lang = _operator_lang(context)
    draft = context.user_data.get("op_complete")
    if not draft or "acres" not in draft:
        return ConversationHandler.END

    try:
        job, bill = await sync_to_async(_complete_job_and_bill_sync, thread_sensitive=True)(
            draft["operator_id"], draft
        )
    except ValidationError as exc:
        context.user_data.pop("op_complete", None)
        detail = " ".join(exc.messages)
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(lang, f"काम पूरा नहीं हो सका: {detail}", f"Could not complete job: {detail}"),
        )
        return ConversationHandler.END

    context.user_data.pop("op_complete", None)
    farmer = job.assignment.booking.farmer
    bill_total = await sync_to_async(lambda b: b.total, thread_sensitive=True)(bill)
    farmer_msg = await sync_to_async(job_completed, thread_sensitive=True)(
        job, bill, settings.UPI_VPA
    )

    await sync_to_async(notify, thread_sensitive=True)(
        farmer=farmer,
        template_key=f"job_completed:{job.pk}",
        text=farmer_msg,
        reply_markup=job_confirmation_keyboard(job.pk, farmer.preferred_language).to_dict(),
    )

    total_str = inr(bill_total)
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=pick(
            lang,
            f"काम पूरा हुआ! बिल {bill.number} ({total_str}) बन गया और किसान को भेज दिया गया।",
            f"Job completed! Bill {bill.number} ({total_str}) created and sent to the farmer.",
        ),
    )
    return ConversationHandler.END


# --- Farmer Confirm / Dispute Job Callbacks ----------------------------------


def _record_job_confirmation_sync(farmer_id: int, job_id: int, action: str) -> str:
    with transaction.atomic():
        job = (
            Job.objects.select_for_update()
            .select_related("assignment__booking")
            .filter(pk=job_id)
            .first()
        )
        if job is None or job.assignment.booking.farmer_id != farmer_id:
            return "not_owner"
        if job.farmer_confirmation != Job.FarmerConfirmation.PENDING:
            return "already_set"
        job.farmer_confirmation = (
            Job.FarmerConfirmation.CONFIRMED
            if action == "ok"
            else Job.FarmerConfirmation.DISPUTED
        )
        job.confirmed_at = timezone.now()
        job.save(update_fields=["farmer_confirmation", "confirmed_at"])
        return action


async def job_confirmation_action(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle farmer job:ok:<id> and job:bad:<id> callbacks."""
    query = update.callback_query
    await query.answer()

    farmer = await _require_linked_farmer(update, context)
    if farmer is None:
        return
    lang = context.user_data.get("lang") or farmer.preferred_language or "hi"

    _, action, raw_id = query.data.split(":")
    outcome = await sync_to_async(_record_job_confirmation_sync, thread_sensitive=True)(
        farmer.pk, int(raw_id), action
    )
    if outcome == "not_owner":
        text = pick(
            lang,
            "आप केवल अपने काम की पुष्टि कर सकते हैं।",
            "You can only confirm your own job.",
        )
    elif outcome == "already_set":
        text = pick(
            lang,
            "इस काम पर आपकी प्रतिक्रिया पहले ही दर्ज हो चुकी है।",
            "Your response for this job has already been recorded.",
        )
    elif outcome == "ok":
        text = pick(
            lang,
            "पुष्टि करने के लिए धन्यवाद! 🙏",
            "Thank you for confirming!",
        )
    else:
        text = pick(lang, "ऑफिस आपसे संपर्क करेगा", "The office will contact you")

    await context.bot.send_message(chat_id=update.effective_chat.id, text=text)


# --- Report Breakdown --------------------------------------------------------


def _breakdown_machines_sync(operator_id: int) -> list[dict]:
    _, start_dt, end_dt = _today_ist_bounds()
    today_ids = list(
        Assignment.objects.filter(
            operator_id=operator_id,
            is_active=True,
            slot__overlap=DateTimeTZRange(start_dt, end_dt),
        )
        .order_by(
            Func("slot", function="lower", output_field=DateTimeField()).asc(nulls_first=True),
            "pk",
        )
        .values_list("machine_id", flat=True)
    )
    rank = {}
    for idx, machine_id in enumerate(today_ids):
        rank.setdefault(machine_id, idx)

    machines = list(
        Machine.objects.exclude(status=Machine.Status.RETIRED)
        .select_related("machine_type")
        .order_by("name", "pk")
    )
    machines.sort(key=lambda m: (0 if m.pk in rank else 1, rank.get(m.pk, 0), m.name, m.pk))
    return [
        {"id": m.pk, "label": f"{m.name} ({m.machine_type.name})"}
        for m in machines
    ]


def _get_non_retired_machine_sync(machine_id: int) -> Machine | None:
    return Machine.objects.exclude(status=Machine.Status.RETIRED).filter(pk=machine_id).first()


def _execute_breakdown_sync(operator_id: int, machine_id: int, description: str):
    operator = Operator.objects.get(pk=operator_id, is_active=True)
    machine = Machine.objects.get(pk=machine_id)
    return report_breakdown(machine, description, reported_by=operator)


async def breakdown_entry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()

    operator = await _require_linked_operator(update, context)
    if operator is None:
        return ConversationHandler.END
    lang = _operator_lang(context)
    machines = await sync_to_async(_breakdown_machines_sync, thread_sensitive=True)(operator.pk)
    if not machines:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(lang, "कोई सक्रिय मशीन नहीं मिली।", "No active machines found."),
        )
        return ConversationHandler.END

    context.user_data["op_breakdown"] = {"operator_id": operator.pk}
    rows = [
        [InlineKeyboardButton(m["label"], callback_data=f"op:bd_m:{m['id']}")]
        for m in machines
    ]
    rows.append([cancel_button(lang, "op:cancel")])
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=pick(lang, "किस मशीन में खराबी है?", "Which machine has a breakdown?"),
        reply_markup=InlineKeyboardMarkup(rows),
    )
    return BD_PICK


async def breakdown_pick_machine(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    lang = _operator_lang(context)
    draft = context.user_data.get("op_breakdown")
    if not draft:
        return ConversationHandler.END

    machine_id = int(query.data.split(":")[2])
    machine = await sync_to_async(_get_non_retired_machine_sync, thread_sensitive=True)(machine_id)
    if machine is None:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(lang, "यह मशीन उपलब्ध नहीं है।", "This machine is not available."),
        )
        return ConversationHandler.END

    draft["machine_id"] = machine.pk
    draft["machine_name"] = machine.name
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=pick(
            lang,
            f"{machine.name} में क्या खराबी है? विवरण लिखें:",
            f"What is wrong with {machine.name}? Type a description:",
        ),
        reply_markup=_op_cancel_keyboard(lang),
    )
    return BD_DESC


async def breakdown_receive_desc(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    lang = _operator_lang(context)
    draft = context.user_data.get("op_breakdown")
    if not draft or "machine_id" not in draft:
        return ConversationHandler.END

    desc = (update.effective_message.text or "").strip()
    if not desc or len(desc) > 500:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(
                lang,
                "कृपया खराबी का विवरण लिखें (अधिकतम 500 अक्षर):",
                "Please enter a breakdown description (up to 500 characters):",
            ),
            reply_markup=_op_cancel_keyboard(lang),
        )
        return BD_DESC

    draft["description"] = desc
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton(pick(lang, "हाँ, रिपोर्ट करें", "Yes, report"), callback_data="op:bd_confirm")],
        [cancel_button(lang, "op:cancel")],
    ])
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=pick(
            lang,
            f"खराबी रिपोर्ट जांचें:\nमशीन: {draft['machine_name']}\nविवरण: {desc}",
            f"Please confirm breakdown report:\nMachine: {draft['machine_name']}\nDescription: {desc}",
        ),
        reply_markup=keyboard,
    )
    return BD_CONFIRM


async def breakdown_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    lang = _operator_lang(context)
    draft = context.user_data.get("op_breakdown")
    if not draft or "description" not in draft:
        return ConversationHandler.END

    try:
        await sync_to_async(_execute_breakdown_sync, thread_sensitive=True)(
            draft["operator_id"], draft["machine_id"], draft["description"]
        )
    except ValidationError as exc:
        context.user_data.pop("op_breakdown", None)
        detail = " ".join(exc.messages)
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(lang, f"खराबी दर्ज नहीं हो सकी: {detail}", f"Could not report breakdown: {detail}"),
        )
        return ConversationHandler.END

    machine_name = draft["machine_name"]
    context.user_data.pop("op_breakdown", None)
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=pick(
            lang,
            f"{machine_name} की खराबी दर्ज हो गई है। मशीन अब खराब चिह्नित है।",
            f"Breakdown reported for {machine_name}. Machine is now marked BROKEN.",
        ),
    )
    return ConversationHandler.END


# --- Shared Conversation Cancel / Escape / Timeout ---------------------------


async def cancel_operator_flow(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if update.callback_query:
        await update.callback_query.answer()
    lang = _operator_lang(context)
    for key in ("op_start", "op_complete", "op_breakdown"):
        context.user_data.pop(key, None)
    if update.effective_chat:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(lang, "प्रक्रिया रद्द कर दी गई।", "Action cancelled."),
        )
    return ConversationHandler.END


async def escape_operator_to_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    for key in ("op_start", "op_complete", "op_breakdown"):
        context.user_data.pop(key, None)
    await start(update, context)
    return ConversationHandler.END


async def timeout_operator_flow(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    lang = _operator_lang(context)
    for key in ("op_start", "op_complete", "op_breakdown"):
        context.user_data.pop(key, None)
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


def _operator_fallbacks() -> list:
    return [
        CommandHandler(["start", "help"], escape_operator_to_menu, filters=filters.ChatType.PRIVATE),
        CommandHandler("cancel", cancel_operator_flow, filters=filters.ChatType.PRIVATE),
        CallbackQueryHandler(cancel_operator_flow, pattern=r"^op:cancel$"),
    ]


def start_job_conversation_handler() -> ConversationHandler:
    private_text = filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE
    private_photo = filters.PHOTO & filters.ChatType.PRIVATE
    return ConversationHandler(
        entry_points=[CallbackQueryHandler(start_job_entry, pattern=r"^menu:start_job$")],
        states={
            START_PICK: [CallbackQueryHandler(start_pick_assignment, pattern=r"^op:start:\d+$")],
            START_METER: [
                MessageHandler(private_photo, start_receive_photo),
                MessageHandler(private_text, start_receive_text),
            ],
            START_CONFIRM_PHOTO: [
                CallbackQueryHandler(start_confirm_photo, pattern=r"^op:start_ok:(?:yes|no)$")
            ],
            ConversationHandler.TIMEOUT: [TypeHandler(Update, timeout_operator_flow)],
        },
        fallbacks=_operator_fallbacks(),
        allow_reentry=True,
        conversation_timeout=timedelta(minutes=settings.BOT_CONVERSATION_TIMEOUT_MINUTES),
    )


def complete_job_conversation_handler() -> ConversationHandler:
    private_text = filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE
    private_photo = filters.PHOTO & filters.ChatType.PRIVATE
    return ConversationHandler(
        entry_points=[CallbackQueryHandler(complete_job_entry, pattern=r"^menu:complete_job$")],
        states={
            COMP_PICK: [CallbackQueryHandler(complete_pick_job, pattern=r"^op:comp:\d+$")],
            COMP_METER: [
                MessageHandler(private_photo, complete_receive_photo),
                MessageHandler(private_text, complete_receive_text),
            ],
            COMP_CONFIRM_PHOTO: [
                CallbackQueryHandler(complete_confirm_photo, pattern=r"^op:comp_ok:(?:yes|no)$")
            ],
            COMP_ACRES: [
                CallbackQueryHandler(complete_same_acres, pattern=r"^op:comp_acres:booked$"),
                MessageHandler(private_text, complete_receive_acres),
            ],
            COMP_CONFIRM: [
                CallbackQueryHandler(complete_confirm, pattern=r"^op:comp_confirm$"),
            ],
            ConversationHandler.TIMEOUT: [TypeHandler(Update, timeout_operator_flow)],
        },
        fallbacks=_operator_fallbacks(),
        allow_reentry=True,
        conversation_timeout=timedelta(minutes=settings.BOT_CONVERSATION_TIMEOUT_MINUTES),
    )


def breakdown_conversation_handler() -> ConversationHandler:
    private_text = filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE
    return ConversationHandler(
        entry_points=[CallbackQueryHandler(breakdown_entry, pattern=r"^menu:breakdown$")],
        states={
            BD_PICK: [CallbackQueryHandler(breakdown_pick_machine, pattern=r"^op:bd_m:\d+$")],
            BD_DESC: [MessageHandler(private_text, breakdown_receive_desc)],
            BD_CONFIRM: [CallbackQueryHandler(breakdown_confirm, pattern=r"^op:bd_confirm$")],
            ConversationHandler.TIMEOUT: [TypeHandler(Update, timeout_operator_flow)],
        },
        fallbacks=_operator_fallbacks(),
        allow_reentry=True,
        conversation_timeout=timedelta(minutes=settings.BOT_CONVERSATION_TIMEOUT_MINUTES),
    )
