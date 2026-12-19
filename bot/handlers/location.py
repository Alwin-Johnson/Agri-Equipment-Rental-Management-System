"""Record the field location of an operator's in-progress job."""

from datetime import timedelta
from decimal import Decimal

from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.exceptions import ValidationError
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
)
from telegram.ext import (
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    TypeHandler,
    filters,
)

from bot.handlers.access import operator_language, require_linked_operator
from bookings.models import Booking
from bot.handlers.operator import (
    format_slot_range,
    today_ist_bounds,
)
from bot.handlers.start import start
from bot.keyboards import cancel_button
from bot.language import pick
from bot.services.session import clear_operator_drafts
from operations.models import Job
from operations.services import set_job_location


L_PICK, L_LOC = range(2)

SKIP_TEXT = r"^\s*(?:Skip|छोड़ें)\s*$"


def _in_progress_jobs_sync(operator_id: int) -> list[dict]:
    tz, _, _ = today_ist_bounds()
    jobs = (
        Job.objects.filter(
            assignment__operator_id=operator_id,
            assignment__is_active=True,
            assignment__booking__status=Booking.Status.IN_PROGRESS,
            started_at__isnull=False,
            ended_at__isnull=True,
        )
        .select_related("assignment__booking__farmer", "assignment__machine")
        .order_by("started_at", "pk")
    )
    return [
        {
            "id": job.pk,
            "label": (
                f"{job.assignment.machine.name} · "
                f"{job.assignment.booking.farmer.name} · "
                f"{format_slot_range(job.assignment.slot, tz)}"
            ),
        }
        for job in jobs
    ]


def _verify_job_sync(operator_id: int, job_id: int) -> bool:
    return Job.objects.filter(
        pk=job_id,
        assignment__operator_id=operator_id,
        assignment__is_active=True,
        assignment__booking__status=Booking.Status.IN_PROGRESS,
        started_at__isnull=False,
        ended_at__isnull=True,
    ).exists()


def _save_location_sync(operator_id: int, job_id: int, lat: str, lng: str) -> Job | None:
    job = Job.objects.filter(
        pk=job_id,
        assignment__operator_id=operator_id,
        assignment__is_active=True,
        assignment__operator__is_active=True,
    ).first()
    if job is None:
        return None
    return set_job_location(job, lat, lng)


def _location_keyboard(lang: str) -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton(pick(lang, "लोकेशन भेजें", "Share location"), request_location=True)],
            [pick(lang, "छोड़ें", "Skip")],
        ],
        one_time_keyboard=True,
        resize_keyboard=True,
    )


async def location_entry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()

    operator = await require_linked_operator(update, context)
    if operator is None:
        return ConversationHandler.END
    lang = operator_language(context)
    jobs = await sync_to_async(_in_progress_jobs_sync, thread_sensitive=True)(operator.pk)
    if not jobs:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(lang, "लोकेशन भेजने के लिए कोई चल रहा काम नहीं है।", "No active job to share a location for."),
        )
        return ConversationHandler.END

    context.user_data["op_location"] = {"operator_id": operator.pk}
    rows = [
        [InlineKeyboardButton(item["label"], callback_data=f"loc:pick:{item['id']}")]
        for item in jobs
    ]
    rows.append([cancel_button(lang, "op:cancel")])
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=pick(lang, "किस काम की लोकेशन भेजनी है?", "Which job is this location for?"),
        reply_markup=InlineKeyboardMarkup(rows),
    )
    return L_PICK


async def location_pick_job(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    lang = operator_language(context)
    draft = context.user_data.get("op_location")
    if not draft:
        return ConversationHandler.END

    job_id = int(query.data.split(":")[2])
    allowed = await sync_to_async(_verify_job_sync, thread_sensitive=True)(
        draft["operator_id"], job_id
    )
    if not allowed:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(lang, "यह काम अब सक्रिय नहीं है।", "This job is no longer active."),
        )
        return ConversationHandler.END

    draft["job_id"] = job_id
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=pick(
            lang,
            "नीचे 'लोकेशन भेजें' दबाएँ या 'छोड़ें' चुनें:",
            "Tap 'Share location' below, or choose 'Skip':",
        ),
        reply_markup=_location_keyboard(lang),
    )
    return L_LOC


async def location_receive(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    lang = operator_language(context)
    draft = context.user_data.get("op_location")
    if not draft or "job_id" not in draft:
        return ConversationHandler.END

    location = update.effective_message.location
    if location is None:
        return L_LOC
    # Float coordinates are converted to a decimal string; the service owns
    # range validation and never receives a binary float.
    lat = str(Decimal(str(location.latitude)))
    lng = str(Decimal(str(location.longitude)))
    try:
        job = await sync_to_async(_save_location_sync, thread_sensitive=True)(
            draft["operator_id"], draft["job_id"], lat, lng
        )
    except ValidationError as exc:
        job = None
        detail = " ".join(exc.messages)
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(lang, f"लोकेशन दर्ज नहीं हुई: {detail}", f"Could not save location: {detail}"),
            reply_markup=ReplyKeyboardRemove(),
        )
        return ConversationHandler.END

    context.user_data.pop("op_location", None)
    if job is None:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(lang, "यह काम अब सक्रिय नहीं है।", "This job is no longer active."),
            reply_markup=ReplyKeyboardRemove(),
        )
        return ConversationHandler.END

    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=pick(lang, "काम की लोकेशन दर्ज हो गई।", "Job location recorded."),
        reply_markup=ReplyKeyboardRemove(),
    )
    return ConversationHandler.END


async def location_skip(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    lang = operator_language(context)
    context.user_data.pop("op_location", None)
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=pick(lang, "लोकेशन साझा नहीं की गई।", "Location not shared."),
        reply_markup=ReplyKeyboardRemove(),
    )
    return ConversationHandler.END


async def escape_location_to_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Dismiss the reply keyboard before returning to the role menu."""
    if update.callback_query:
        await update.callback_query.answer()
    if update.effective_chat:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(operator_language(context), "लोकेशन संक्रीय बंद।", "Location prompt closed."),
            reply_markup=ReplyKeyboardRemove(),
        )
    await start(update, context)
    return ConversationHandler.END


async def cancel_location_flow(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if update.callback_query:
        await update.callback_query.answer()
    clear_operator_drafts(context)
    if update.effective_chat:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(operator_language(context), "प्रक्रिया रद्द कर दी गई।", "Action cancelled."),
            reply_markup=ReplyKeyboardRemove(),
        )
    return ConversationHandler.END


def location_conversation_handler() -> ConversationHandler:
    private_text = filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE
    return ConversationHandler(
        entry_points=[CallbackQueryHandler(location_entry, pattern=r"^menu:location$")],
        states={
            L_PICK: [CallbackQueryHandler(location_pick_job, pattern=r"^loc:pick:\d+$")],
            L_LOC: [
                MessageHandler(filters.LOCATION & filters.ChatType.PRIVATE, location_receive),
                MessageHandler(filters.Regex(SKIP_TEXT) & private_text, location_skip),
            ],
            ConversationHandler.TIMEOUT: [TypeHandler(Update, cancel_location_flow)],
        },
        fallbacks=[
            CallbackQueryHandler(escape_location_to_menu, pattern=r"^menu:"),
            CommandHandler(["start", "help"], escape_location_to_menu, filters=filters.ChatType.PRIVATE),
            CommandHandler("cancel", cancel_location_flow, filters=filters.ChatType.PRIVATE),
            CallbackQueryHandler(cancel_location_flow, pattern=r"^op:cancel$"),
        ],
        allow_reentry=True,
        conversation_timeout=timedelta(minutes=settings.BOT_CONVERSATION_TIMEOUT_MINUTES),
    )
