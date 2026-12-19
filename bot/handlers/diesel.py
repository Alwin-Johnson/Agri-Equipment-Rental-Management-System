"""Record a diesel fill against a machine (and optionally one of today's jobs)."""

from datetime import datetime, timedelta
from decimal import Decimal

from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db.backends.postgresql.psycopg_any import DateTimeTZRange
from django.utils import timezone
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    CallbackQueryHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    TypeHandler,
    filters,
)

from bot.handlers.access import operator_language, require_linked_operator
from bot.handlers.operator import (
    format_slot_range,
    operator_fallbacks,
    timeout_operator_flow,
    today_assignments,
    today_ist_bounds,
)
from bot.handlers.start import start
from bot.keyboards import back_cancel_keyboard, cancel_button, operator_cancel_keyboard, yes_no_keyboard
from bot.language import pick
from bot.services.parsing import (
    normalize_digits,
    parse_nonnegative_decimal,
    parse_positive_decimal,
)
from core.formatting import format_decimal
from operations.models import DieselFill, Job
from operations.services import record_diesel_fill


D_PICK, D_JOB, D_LITRES, D_COST, D_WHEN, D_WHEN_TEXT, D_CONFIRM = range(7)

DATETIME_FORMATS = ("%d/%m %H:%M", "%d/%m/%y %H:%M", "%d/%m/%Y %H:%M")


def _diesel_machines_sync(operator_id: int) -> list[dict]:
    machines = {assignment.machine_id: assignment.machine for assignment in today_assignments(operator_id)}
    return [
        {"id": machine.pk, "label": machine.name}
        for machine in machines.values()
    ]


def _verify_machine_sync(operator_id: int, machine_id: int) -> str | None:
    assignment = today_assignments(operator_id).filter(machine_id=machine_id).first()
    return assignment.machine.name if assignment else None


def _diesel_jobs_sync(operator_id: int, machine_id: int) -> list[dict]:
    _, start_dt, end_dt = today_ist_bounds()
    jobs = (
        Job.objects.filter(
            assignment__operator_id=operator_id,
            assignment__machine_id=machine_id,
            assignment__is_active=True,
            assignment__slot__overlap=DateTimeTZRange(start_dt, end_dt),
            started_at__isnull=False,
        )
        .select_related("assignment__booking__farmer")
        .order_by("started_at", "pk")
    )
    return [
        {
            "id": job.pk,
            "label": f"{job.assignment.booking.farmer.name} · {format_slot_range(job.assignment.slot, timezone.get_default_timezone())}",
        }
        for job in jobs
    ]


def _verify_job_sync(operator_id: int, machine_id: int, job_id: int) -> str | None:
    job = (
        Job.objects.filter(
            pk=job_id,
            assignment__operator_id=operator_id,
            assignment__machine_id=machine_id,
            assignment__is_active=True,
        )
        .select_related("assignment__booking__farmer")
        .first()
    )
    return job.assignment.booking.farmer.name if job else None


def _record_fill_sync(
    operator_id: int,
    machine_id: int,
    job_id: int | None,
    litres: str,
    cost: str,
    filled_at: str | None,
) -> tuple[DieselFill, str, str]:
    from core.models import Machine, Operator

    machine = Machine.objects.filter(pk=machine_id).first()
    operator = Operator.objects.filter(pk=operator_id, is_active=True).first()
    if machine is None or operator is None:
        raise ValidationError("This machine or operator is no longer available.")
    job = None
    if job_id is not None:
        job = Job.objects.filter(
            pk=job_id, assignment__operator_id=operator_id, assignment__machine_id=machine_id,
            assignment__is_active=True, started_at__isnull=False,
        ).first()
        if job is None:
            raise ValidationError("You can only record diesel against your own job on this machine.")
    when = datetime.fromisoformat(filled_at) if filled_at else timezone.now()
    fill = record_diesel_fill(
        machine=machine,
        litres=Decimal(litres),
        cost=Decimal(cost),
        filled_at=when,
        job=job,
        operator=operator,
    )
    return fill, machine.name, job.assignment.booking.farmer.name if job else ""


def parse_filled_at(raw: str | None) -> datetime | None:
    """Parse d/m H:M or d/m/y H:M (ASCII or Devanagari), never in the future."""
    normalized = normalize_digits(raw)
    parsed = None
    has_year = False
    for fmt in DATETIME_FORMATS:
        try:
            parsed = datetime.strptime(normalized, fmt)
            has_year = "%y" in fmt or "%Y" in fmt
            break
        except ValueError:
            continue
    if parsed is None:
        return None
    tz = timezone.get_default_timezone()
    if not has_year:
        # strptime defaults the year to 1900; use the current local year, and
        # the previous one when the date would otherwise be in the future.
        current_year = timezone.localdate().year
        parsed = parsed.replace(year=current_year)
    when = parsed.replace(tzinfo=tz)
    if when > timezone.now():
        if not has_year:
            when = when.replace(year=when.year - 1)
        else:
            return None
    return when


async def diesel_entry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()

    operator = await require_linked_operator(update, context)
    if operator is None:
        return ConversationHandler.END
    lang = operator_language(context)
    machines = await sync_to_async(_diesel_machines_sync, thread_sensitive=True)(operator.pk)
    if not machines:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(lang, "आज आपके पास कोई मशीन नहीं है।", "No machine assigned to you today."),
        )
        return ConversationHandler.END

    context.user_data["op_diesel"] = {"operator_id": operator.pk}
    rows = [
        [InlineKeyboardButton(item["label"], callback_data=f"dsl:m:{item['id']}")]
        for item in machines
    ]
    rows.append([cancel_button(lang, "op:cancel")])
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=pick(lang, "किस मशीन में डीज़ल डाला?", "Which machine did you fill with diesel?"),
        reply_markup=InlineKeyboardMarkup(rows),
    )
    return D_PICK


async def diesel_pick_machine(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    lang = operator_language(context)
    draft = context.user_data.get("op_diesel")
    if not draft:
        return ConversationHandler.END

    machine_id = int(query.data.split(":")[2])
    name = await sync_to_async(_verify_machine_sync, thread_sensitive=True)(
        draft["operator_id"], machine_id
    )
    if name is None:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(lang, "यह मशीन आज आपके पास नहीं है।", "This machine is not assigned to you today."),
        )
        return ConversationHandler.END

    draft.update({"machine_id": machine_id, "machine_name": name})
    jobs = await sync_to_async(_diesel_jobs_sync, thread_sensitive=True)(
        draft["operator_id"], machine_id
    )
    rows = [
        [InlineKeyboardButton(item["label"], callback_data=f"dsl:j:{item['id']}")]
        for item in jobs
    ]
    rows.append([
        InlineKeyboardButton(
            pick(lang, "किसी काम से जोड़ें नहीं", "No job"), callback_data="dsl:j:none"
        )
    ])
    rows.append([cancel_button(lang, "op:cancel")])
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=pick(
            lang,
            "यह डीज़ल किस काम के दौरान डाला गया? (वैकल्पिक)",
            "Was this fill during one of your jobs? (optional)",
        ),
        reply_markup=InlineKeyboardMarkup(rows),
    )
    return D_JOB


async def diesel_pick_job(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    lang = operator_language(context)
    draft = context.user_data.get("op_diesel")
    if not draft or "machine_id" not in draft:
        return ConversationHandler.END

    raw_job = query.data.split(":")[2]
    if raw_job == "none":
        draft["job_id"] = None
    else:
        job_id = int(raw_job)
        farmer_name = await sync_to_async(_verify_job_sync, thread_sensitive=True)(
            draft["operator_id"], draft["machine_id"], job_id
        )
        if farmer_name is None:
            await context.bot.send_message(
                chat_id=update.effective_chat.id,
                text=pick(lang, "यह काम आपकी मशीन का नहीं है।", "That job does not belong to this machine."),
            )
            return ConversationHandler.END
        draft["job_id"] = job_id
        draft["job_label"] = farmer_name

    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=pick(lang, "कितने लीटर डीज़ल डाला? (जैसे 12.5):", "How many litres were filled (for example 12.5)?"),
        reply_markup=operator_cancel_keyboard(lang),
    )
    return D_LITRES


async def diesel_receive_litres(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    lang = operator_language(context)
    draft = context.user_data.get("op_diesel")
    if not draft or "machine_id" not in draft:
        return ConversationHandler.END

    litres = parse_positive_decimal(update.effective_message.text)
    if litres is None:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(lang, "कृपया 0 से बड़ी सही मात्रा लिखें (जैसे 12.5):", "Please enter a positive number of litres (for example 12.5):"),
            reply_markup=operator_cancel_keyboard(lang),
        )
        return D_LITRES

    draft["litres"] = str(litres)
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=pick(lang, "इस डीज़ल की कुल कीमत कितनी है? (जैसे 1200):", "What was the total cost (for example 1200)?"),
        reply_markup=operator_cancel_keyboard(lang),
    )
    return D_COST


async def diesel_receive_cost(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    lang = operator_language(context)
    draft = context.user_data.get("op_diesel")
    if not draft or "litres" not in draft:
        return ConversationHandler.END

    cost = parse_nonnegative_decimal(update.effective_message.text)
    if cost is None:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(lang, "कृपया सही राशि लिखें (0 भी मान्य है):", "Please enter a valid amount (0 is allowed):"),
            reply_markup=operator_cancel_keyboard(lang),
        )
        return D_COST

    draft["cost"] = str(cost)
    return await _prompt_filled_at(update.effective_chat.id, context)


async def _prompt_filled_at(chat_id: int, context: ContextTypes.DEFAULT_TYPE) -> int:
    lang = operator_language(context)
    rows = [
        [InlineKeyboardButton(pick(lang, "अभी", "Now"), callback_data="dsl:when:now")],
        [InlineKeyboardButton(pick(lang, "तारीख और समय लिखें", "Type date-time"), callback_data="dsl:when:text")],
        [cancel_button(lang, "op:cancel")],
    ]
    await context.bot.send_message(
        chat_id=chat_id,
        text=pick(lang, "डीज़ल कब डाला गया?", "When was the diesel filled?"),
        reply_markup=InlineKeyboardMarkup(rows),
    )
    return D_WHEN


async def diesel_when_now(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    draft = context.user_data.get("op_diesel")
    if not draft or "cost" not in draft:
        return ConversationHandler.END
    draft["filled_at"] = None
    return await _show_diesel_summary(update.effective_chat.id, context, draft)


async def diesel_when_text_entry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    draft = context.user_data.get("op_diesel")
    if not draft or "cost" not in draft:
        return ConversationHandler.END
    lang = operator_language(context)
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=pick(
            lang,
            "तारीख और समय लिखें, जैसे 19/12 14:30 या 19/12/26 14:30:",
            "Type the date and time, for example 19/12 14:30 or 19/12/26 14:30:",
        ),
        reply_markup=back_cancel_keyboard(lang, "dsl:when:back"),
    )
    return D_WHEN_TEXT


async def diesel_when_back(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    draft = context.user_data.get("op_diesel")
    if not draft or "cost" not in draft:
        return ConversationHandler.END
    return await _prompt_filled_at(update.effective_chat.id, context)


async def diesel_receive_when_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    lang = operator_language(context)
    draft = context.user_data.get("op_diesel")
    if not draft or "cost" not in draft:
        return ConversationHandler.END

    when = parse_filled_at(update.effective_message.text)
    if when is None:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(
                lang,
                "कृपया अतीत की तारीख और समय लिखें (जैसे 19/12 14:30):",
                "Please enter a past date and time (for example 19/12 14:30):",
            ),
            reply_markup=back_cancel_keyboard(lang, "dsl:when:back"),
        )
        return D_WHEN_TEXT

    draft["filled_at"] = when.isoformat()
    return await _show_diesel_summary(update.effective_chat.id, context, draft)


async def _show_diesel_summary(chat_id: int, context: ContextTypes.DEFAULT_TYPE, draft: dict) -> int:
    lang = operator_language(context)
    when = (
        pick(lang, "अभी", "Now")
        if not draft.get("filled_at")
        else datetime.fromisoformat(draft["filled_at"]).strftime("%d/%m %H:%M")
    )
    litres = format_decimal(Decimal(draft["litres"]))
    cost = format_decimal(Decimal(draft["cost"]))
    job_line = (
        pick(lang, f"काम: {draft['job_label']}\n", f"Job: {draft['job_label']}\n")
        if draft.get("job_label")
        else ""
    )
    text = pick(
        lang,
        f"डीज़ल रिकॉर्ड जांचें:\nमशीन: {draft['machine_name']}\n{job_line}"
        f"मात्रा: {litres} लीटर | कीमत: ₹{cost}\nसमय: {when}",
        f"Check the diesel record:\nMachine: {draft['machine_name']}\n{job_line}"
        f"Litres: {litres} | Cost: ₹{cost}\nTime: {when}",
    )
    await context.bot.send_message(
        chat_id=chat_id,
        text=text,
        reply_markup=yes_no_keyboard(lang, "dsl:confirm:yes", "dsl:confirm:no"),
    )
    return D_CONFIRM


async def diesel_confirm_yes(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    lang = operator_language(context)
    draft = context.user_data.get("op_diesel")
    if not draft or "litres" not in draft or "cost" not in draft:
        return ConversationHandler.END

    args = (
        draft["operator_id"],
        draft["machine_id"],
        draft.get("job_id"),
        draft["litres"],
        draft["cost"],
        draft.get("filled_at"),
    )
    # Drop the draft before the write so a double tap cannot duplicate the fill.
    context.user_data.pop("op_diesel", None)
    try:
        _, machine_name, farmer_name = await sync_to_async(
            _record_fill_sync, thread_sensitive=True
        )(*args)
    except ValidationError as exc:
        detail = " ".join(exc.messages)
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(lang, f"डीज़ल दर्ज नहीं हुआ: {detail}", f"Could not record diesel: {detail}"),
        )
        return ConversationHandler.END

    job_suffix = f" ({farmer_name})" if farmer_name else ""
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=pick(
            lang,
            f"डीज़ल दर्ज हो गया: {machine_name}{job_suffix} · {format_decimal(Decimal(draft['litres']))} लीटर।",
            f"Diesel recorded: {machine_name}{job_suffix} · {format_decimal(Decimal(draft['litres']))} litres.",
        ),
    )
    await start(update, context)
    return ConversationHandler.END


async def diesel_confirm_no(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    draft = context.user_data.get("op_diesel")
    if not draft or "cost" not in draft:
        return ConversationHandler.END
    return await _prompt_filled_at(update.effective_chat.id, context)


def diesel_conversation_handler() -> ConversationHandler:
    private_text = filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE
    return ConversationHandler(
        entry_points=[CallbackQueryHandler(diesel_entry, pattern=r"^menu:diesel$")],
        states={
            D_PICK: [CallbackQueryHandler(diesel_pick_machine, pattern=r"^dsl:m:\d+$")],
            D_JOB: [
                CallbackQueryHandler(diesel_pick_job, pattern=r"^dsl:j:(?:\d+|none)$"),
            ],
            D_LITRES: [MessageHandler(private_text, diesel_receive_litres)],
            D_COST: [MessageHandler(private_text, diesel_receive_cost)],
            D_WHEN: [
                CallbackQueryHandler(diesel_when_now, pattern=r"^dsl:when:now$"),
                CallbackQueryHandler(diesel_when_text_entry, pattern=r"^dsl:when:text$"),
            ],
            D_WHEN_TEXT: [
                MessageHandler(private_text, diesel_receive_when_text),
                CallbackQueryHandler(diesel_when_back, pattern=r"^dsl:when:back$"),
            ],
            D_CONFIRM: [
                CallbackQueryHandler(diesel_confirm_yes, pattern=r"^dsl:confirm:yes$"),
                CallbackQueryHandler(diesel_confirm_no, pattern=r"^dsl:confirm:no$"),
            ],
            ConversationHandler.TIMEOUT: [TypeHandler(Update, timeout_operator_flow)],
        },
        fallbacks=operator_fallbacks(),
        allow_reentry=True,
        conversation_timeout=timedelta(minutes=settings.BOT_CONVERSATION_TIMEOUT_MINUTES),
    )
