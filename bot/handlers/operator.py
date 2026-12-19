"""Shared operator conversation actions, meter OCR and today's job list."""

import logging
from datetime import datetime, time, timedelta
from decimal import Decimal

from asgiref.sync import sync_to_async
from django.db.backends.postgresql.psycopg_any import DateTimeTZRange
from django.db.models import DateTimeField, Func
from django.utils import timezone
from telegram import Update
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes, ConversationHandler, filters

from ai.ai import read_hour_meter
from bookings.models import Assignment
from bot.handlers.access import operator_language, require_linked_operator
from bot.handlers.start import start
from bot.language import is_hindi, pick
from bot.services.session import clear_operator_drafts
from core.formatting import format_decimal
from operations.models import Job


logger = logging.getLogger(__name__)

def today_ist_bounds():
    tz = timezone.get_default_timezone()
    today = timezone.localdate(timezone.now(), tz)
    start_dt = datetime.combine(today, time.min, tzinfo=tz)
    end_dt = datetime.combine(today + timedelta(days=1), time.min, tzinfo=tz)
    return tz, start_dt, end_dt


def format_slot_range(slot, tz) -> str:
    if not slot or not slot.lower or not slot.upper:
        return "—"
    s = timezone.localtime(slot.lower, tz)
    e = timezone.localtime(slot.upper, tz)
    if s.date() == e.date():
        return f"{s:%H:%M}–{e:%H:%M}"
    return f"{s:%d/%m %H:%M}–{e:%d/%m %H:%M}"


def today_assignments(operator_id: int):
    _, start_dt, end_dt = today_ist_bounds()
    return (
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


def _todays_jobs_sync(operator_id: int) -> list[dict]:
    tz, _, _ = today_ist_bounds()
    assignments = today_assignments(operator_id)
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
            "time_range": format_slot_range(assignment.slot, tz),
            "farmer_name": booking.farmer.name,
            "farmer_phone": booking.farmer.phone,
            "village": booking.village.name,
            "machine": assignment.machine.name,
            "acres": format_decimal(booking.area_acres),
            "state_hi": state_hi,
            "state_en": state_en,
        })
    return rows


async def show_todays_jobs(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """List this operator's active assignments overlapping today (IST)."""
    operator = await require_linked_operator(update, context)
    if operator is None:
        return
    lang = operator_language(context)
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


async def download_photo(update: Update) -> bytes | None:
    try:
        photo_size = update.effective_message.photo[-1]
        tg_file = await photo_size.get_file()
        return bytes(await tg_file.download_as_bytearray())
    except Exception as exc:
        logger.warning("Photo download failed: %s", type(exc).__name__)
        return None


async def download_and_read_meter(update: Update) -> tuple[bytes | None, Decimal | None]:
    data = await download_photo(update)
    if data is None:
        return None, None
    try:
        reading = await sync_to_async(read_hour_meter, thread_sensitive=True)(data)
    except Exception as exc:
        logger.warning("Hour meter OCR failed: %s", type(exc).__name__)
        return data, None
    return data, reading


async def cancel_operator_flow(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if update.callback_query:
        await update.callback_query.answer()
    lang = operator_language(context)
    clear_operator_drafts(context)
    if update.effective_chat:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(lang, "प्रक्रिया रद्द कर दी गई।", "Action cancelled."),
        )
    return ConversationHandler.END


async def escape_operator_to_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if update.callback_query:
        await update.callback_query.answer()
    await start(update, context)
    return ConversationHandler.END


async def timeout_operator_flow(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    lang = operator_language(context)
    clear_operator_drafts(context)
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


def operator_fallbacks() -> list:
    return [
        CommandHandler(["start", "help"], escape_operator_to_menu, filters=filters.ChatType.PRIVATE),
        CommandHandler("cancel", cancel_operator_flow, filters=filters.ChatType.PRIVATE),
        CallbackQueryHandler(cancel_operator_flow, pattern=r"^op:cancel$"),
        # A menu tap must not be swallowed by a half-finished operator flow.
        CallbackQueryHandler(escape_operator_to_menu, pattern=r"^menu:"),
    ]
