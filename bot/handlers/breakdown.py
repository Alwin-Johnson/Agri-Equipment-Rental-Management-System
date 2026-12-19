"""Operator breakdown reporting through Telegram."""

import logging
from datetime import timedelta

from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db.backends.postgresql.psycopg_any import DateTimeTZRange
from django.db.models import DateTimeField, Func
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import CallbackQueryHandler, ContextTypes, ConversationHandler, MessageHandler, TypeHandler, filters

from bookings.models import Assignment
from bot.handlers.access import operator_language, require_linked_operator
from bot.handlers.operator import operator_fallbacks, today_ist_bounds, timeout_operator_flow
from bot.keyboards import cancel_button, operator_cancel_keyboard
from bot.language import pick
from core.models import Machine, Operator
from operations.services import future_assignments_for_machine, report_breakdown


BD_PICK, BD_DESC, BD_CONFIRM = range(3)

logger = logging.getLogger(__name__)


def _breakdown_machines_sync(operator_id: int) -> list[dict]:
    _, start_dt, end_dt = today_ist_bounds()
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


def _future_bookings_sync(machine_id: int) -> int:
    machine = Machine.objects.filter(pk=machine_id).first()
    if machine is None:
        return 0
    return len(future_assignments_for_machine(machine))


async def breakdown_entry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()

    operator = await require_linked_operator(update, context)
    if operator is None:
        return ConversationHandler.END
    lang = operator_language(context)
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
    lang = operator_language(context)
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
        reply_markup=operator_cancel_keyboard(lang),
    )
    return BD_DESC


async def breakdown_receive_desc(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    lang = operator_language(context)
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
            reply_markup=operator_cancel_keyboard(lang),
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
    lang = operator_language(context)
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
    machine_id = draft["machine_id"]
    context.user_data.pop("op_breakdown", None)

    try:
        future_count = await sync_to_async(_future_bookings_sync, thread_sensitive=True)(machine_id)
    except Exception:
        # The breakdown is already committed; a failed re-planning lookup must
        # not undo it or produce a misleading success message.
        logger.warning("Could not count future bookings after breakdown", exc_info=True)
        future_count = 0

    text = pick(
        lang,
        f"{machine_name} की खराबी दर्ज हो गई है। मशीन अब खराब चिह्नित है।",
        f"Breakdown reported for {machine_name}. Machine is now marked BROKEN.",
    )
    if future_count:
        text += "\n" + pick(
            lang,
            f"इस मशीन की {future_count} आगे की बुकिंग को फिर से व्यवस्थित करने की ज़रूरत है (ऑफिस स्टाफ़ इसे संभालता है)।",
            f"{future_count} future bookings on this machine need re-planning (office staff handle this).",
        )
    await context.bot.send_message(chat_id=update.effective_chat.id, text=text)
    return ConversationHandler.END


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
        fallbacks=operator_fallbacks(),
        allow_reentry=True,
        conversation_timeout=timedelta(minutes=settings.BOT_CONVERSATION_TIMEOUT_MINUTES),
    )
