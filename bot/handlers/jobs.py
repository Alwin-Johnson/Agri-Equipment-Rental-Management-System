"""Start and complete assigned field jobs through Telegram."""

from datetime import timedelta
from decimal import Decimal

from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.backends.postgresql.psycopg_any import DateTimeTZRange
from django.db.models import DateTimeField, Func, Q
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    CallbackQueryHandler, ContextTypes, ConversationHandler, MessageHandler, TypeHandler, filters,
)

from billing.models import Bill
from billing.services import get_bill_for_job
from bookings.models import Assignment, Booking
from bot.handlers.access import operator_language, require_linked_operator
from bot.handlers.operator import download_and_read_meter, download_photo, format_slot_range, operator_fallbacks, today_ist_bounds, timeout_operator_flow
from bot.keyboards import cancel_button, job_confirmation_keyboard, operator_cancel_keyboard, meter_confirmation_keyboard
from bot.language import pick
from bot.services.parsing import parse_area_number, parse_meter_reading, parse_stoppage_minutes
from core.formatting import format_decimal
from dashboard.templatetags.ks import inr
from notifications.messages import job_completed
from notifications.models import NotificationLog
from notifications.service import notify
from operations.models import Job
from operations.services import complete_job, start_job


START_PICK, START_METER, START_CONFIRM_PHOTO = range(3)


COMP_PICK, COMP_METER, COMP_CONFIRM_PHOTO, COMP_ACRES, COMP_CONFIRM, COMP_EVIDENCE = range(6)


async def _capture_meter_photo(update: Update, draft: dict) -> Decimal | None:
    photo, reading = await download_and_read_meter(update)
    if photo is not None:
        draft["photo"] = photo
    return reading


async def _ask_meter_confirmation(context, chat_id: int, draft: dict, reading: Decimal, prefix: str) -> None:
    lang = operator_language(context)
    reading_str = format_decimal(reading)
    draft["reading"] = str(reading)
    await context.bot.send_message(
        chat_id=chat_id,
        text=pick(lang, f"{reading_str} सही है?", f"Is {reading_str} right?"),
        reply_markup=meter_confirmation_keyboard(prefix, lang),
    )


def _startable_assignments_sync(operator_id: int) -> list[dict]:
    tz, start_dt, end_dt = today_ist_bounds()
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
            "label": f"{format_slot_range(a.slot, tz)} · {a.booking.farmer.name} · {a.machine.name}",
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


async def start_job_entry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()

    operator = await require_linked_operator(update, context)
    if operator is None:
        return ConversationHandler.END
    lang = operator_language(context)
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
    lang = operator_language(context)
    operator = await require_linked_operator(update, context)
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
        reply_markup=operator_cancel_keyboard(lang),
    )
    return START_METER


async def _finish_start_job(
    chat_id: int, context: ContextTypes.DEFAULT_TYPE, draft: dict, reading: Decimal
) -> int:
    lang = operator_language(context)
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
    reading_str = format_decimal(job.start_hour_meter)
    await context.bot.send_message(
        chat_id=chat_id,
        text=pick(
            lang,
            f"काम शुरू हो गया! {machine_name} ({farmer_name}) · शुरुआती मीटर: {reading_str}",
            f"Job started! {machine_name} ({farmer_name}) · Start meter: {reading_str}",
        ),
        # Same callback as the menu button, so the complete-job conversation picks it up.
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton(pick(lang, "काम पूरा करें", "Complete Job"), callback_data="menu:complete_job")
        ]]),
    )
    return ConversationHandler.END


async def start_receive_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    lang = operator_language(context)
    draft = context.user_data.get("op_start")
    if not draft or "assignment_id" not in draft:
        return ConversationHandler.END

    reading = await _capture_meter_photo(update, draft)

    if reading is None or reading < 0:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(
                lang,
                "फोटो से नंबर नहीं पढ़ा जा सका। कृपया मीटर रीडिंग लिखें:",
                "Could not read the meter from the photo. Please type the reading:",
            ),
            reply_markup=operator_cancel_keyboard(lang),
        )
        return START_METER

    await _ask_meter_confirmation(context, update.effective_chat.id, draft, reading, "op:start_ok")
    return START_CONFIRM_PHOTO


async def start_confirm_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    lang = operator_language(context)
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
            reply_markup=operator_cancel_keyboard(lang),
        )
        return START_METER

    reading = Decimal(draft["reading"])
    return await _finish_start_job(update.effective_chat.id, context, draft, reading)


async def start_receive_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    lang = operator_language(context)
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
            reply_markup=operator_cancel_keyboard(lang),
        )
        return START_METER

    return await _finish_start_job(update.effective_chat.id, context, draft, reading)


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
        "billing_unit": booking.machine_type.billing_unit,
    }


def _complete_job_and_bill_sync(
    operator_id: int, draft: dict
) -> tuple[Job, Bill]:
    with transaction.atomic():
        job = (
            Job.objects.select_for_update()
            .select_related("assignment__booking__farmer", "assignment__booking__machine_type")
            .filter(pk=draft["job_id"], assignment__operator_id=operator_id, assignment__operator__is_active=True)
            .first()
        )
        if job is None:
            raise ValidationError("You can only complete your own job.")
        completed = complete_job(
            job,
            Decimal(draft["end_reading"]),
            Decimal(draft["acres"]),
            photo=draft.get("photo"),
            field_photo=draft.get("field_photo"),
            stoppage_minutes=draft.get("stoppage_minutes"),
        )
        bill = get_bill_for_job(completed)
        if bill is None:
            raise ValidationError("A bill was not created for the completed job.")
        # Ensure farmer & machine_type are accessible after leaving sync block.
        _ = completed.assignment.booking.farmer
        _ = completed.assignment.booking.machine_type
        return completed, bill


async def complete_job_entry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()

    operator = await require_linked_operator(update, context)
    if operator is None:
        return ConversationHandler.END
    lang = operator_language(context)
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
    lang = operator_language(context)
    operator = await require_linked_operator(update, context)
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
    start_str = format_decimal(Decimal(info["start_reading"]))
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=pick(
            lang,
            f"अंतिम ऑवर-मीटर की फोटो भेजें या नंबर लिखें (शुरुआती रीडिंग: {start_str}):",
            f"Send a photo of the end hour-meter or type the reading (start reading: {start_str}):",
        ),
        reply_markup=operator_cancel_keyboard(lang),
    )
    return COMP_METER


async def _prompt_acres_covered(
    chat_id: int, context: ContextTypes.DEFAULT_TYPE, draft: dict
) -> int:
    lang = operator_language(context)
    booked_str = format_decimal(Decimal(draft["booked_acres"]))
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
    lang = operator_language(context)
    draft = context.user_data.get("op_complete")
    if not draft or "job_id" not in draft:
        return ConversationHandler.END

    reading = await _capture_meter_photo(update, draft)

    if reading is None or reading < 0:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(
                lang,
                "फोटो से नंबर नहीं पढ़ा जा सका। कृपया अंतिम मीटर रीडिंग लिखें:",
                "Could not read the meter from the photo. Please type the end reading:",
            ),
            reply_markup=operator_cancel_keyboard(lang),
        )
        return COMP_METER

    start_val = Decimal(draft["start_reading"])
    if reading < start_val:
        start_str = format_decimal(start_val)
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(
                lang,
                f"रीडिंग शुरुआती रीडिंग ({start_str}) से कम नहीं हो सकती। कृपया सही रीडिंग लिखें:",
                f"End reading cannot be less than the start reading ({start_str}). Please type the reading:",
            ),
            reply_markup=operator_cancel_keyboard(lang),
        )
        return COMP_METER

    await _ask_meter_confirmation(context, update.effective_chat.id, draft, reading, "op:comp_ok")
    return COMP_CONFIRM_PHOTO


async def complete_confirm_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    lang = operator_language(context)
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
            reply_markup=operator_cancel_keyboard(lang),
        )
        return COMP_METER

    draft["end_reading"] = draft["reading"]
    return await _prompt_acres_covered(update.effective_chat.id, context, draft)


async def complete_receive_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    lang = operator_language(context)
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
            reply_markup=operator_cancel_keyboard(lang),
        )
        return COMP_METER

    start_val = Decimal(draft["start_reading"])
    if reading < start_val:
        start_str = format_decimal(start_val)
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(
                lang,
                f"अंतिम रीडिंग शुरुआती रीडिंग ({start_str}) से कम नहीं हो सकती। फिर से लिखें:",
                f"End reading must be at least the start reading ({start_str}). Please enter again:",
            ),
            reply_markup=operator_cancel_keyboard(lang),
        )
        return COMP_METER

    draft["end_reading"] = str(reading)
    return await _prompt_acres_covered(update.effective_chat.id, context, draft)


async def _show_complete_summary(
    chat_id: int,
    context: ContextTypes.DEFAULT_TYPE,
    draft: dict,
    *,
    evidence_done: bool = False,
) -> int:
    lang = operator_language(context)
    hours = Decimal(draft["end_reading"]) - Decimal(draft["start_reading"])
    hours_str = format_decimal(hours)
    acres_str = format_decimal(Decimal(draft["acres"]))
    minutes = draft.get("stoppage_minutes", 0)
    details_hi = f"\nरुकावट: {minutes} मिनट" if minutes else ""
    details_en = f"\nStoppage: {minutes} min" if minutes else ""
    if minutes and draft.get("billing_unit") == "HOUR":
        billed = format_decimal(max(Decimal("0"), hours - Decimal(minutes) / 60))
        details_hi += f" | बिल योग्य घंटे: {billed}"
        details_en += f" | Billable hours: {billed}"
    if draft.get("field_photo"):
        details_hi += "\nखेत की फ़ोटो जोड़ी गई।"
        details_en += "\nField photo attached."
    hint_hi = (
        "\n'हो गया' दबाएँ।"
        if evidence_done
        else "\nतैयार खेत की फ़ोटो या गैर-बिल योग्य रुकावट जोड़ने के लिए 'विवरण जोड़ें' दबाएँ।"
    )
    hint_en = (
        "\nTap 'Done' to continue."
        if evidence_done
        else "\nTap 'Add details' to attach a finished-field photo or non-billable stoppage."
    )
    summary_hi = (
        f"कृपया काम का विवरण जांचें:\n"
        f"मशीन: {draft['machine_name']}\n"
        f"किसान: {draft['farmer_name']} ({draft['village_name']})\n"
        f"मीटर: {format_decimal(Decimal(draft['start_reading']))} → {format_decimal(Decimal(draft['end_reading']))} ({hours_str} घंटे)\n"
        f"क्षेत्रफल: {acres_str} एकड़{details_hi}{hint_hi}"
    )
    summary_en = (
        f"Please confirm job completion:\n"
        f"Machine: {draft['machine_name']}\n"
        f"Farmer: {draft['farmer_name']} ({draft['village_name']})\n"
        f"Meter: {format_decimal(Decimal(draft['start_reading']))} → {format_decimal(Decimal(draft['end_reading']))} ({hours_str} hrs)\n"
        f"Area: {acres_str} acres{details_en}{hint_en}"
    )
    text = pick(lang, summary_hi, summary_en)
    if evidence_done:
        await context.bot.send_message(
            chat_id=chat_id,
            text=text,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton(pick(lang, "हो गया", "Done"), callback_data="ev:done")],
                [cancel_button(lang, "op:cancel")],
            ]),
        )
        return COMP_EVIDENCE

    await context.bot.send_message(
        chat_id=chat_id,
        text=text,
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton(pick(lang, "विवरण जोड़ें", "Add details"), callback_data="ev:add")],
            [InlineKeyboardButton(pick(lang, "हाँ, पूरा करें", "Yes, complete"), callback_data="op:comp_confirm")],
            [cancel_button(lang, "op:cancel")],
        ]),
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
    lang = operator_language(context)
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
            reply_markup=operator_cancel_keyboard(lang),
        )
        return COMP_ACRES

    draft["acres"] = str(acres)
    return await _show_complete_summary(update.effective_chat.id, context, draft)


async def _finish_completion(chat_id: int, context: ContextTypes.DEFAULT_TYPE, draft: dict) -> int:
    """Complete one job, issue its bill and notify the farmer."""
    lang = operator_language(context)
    try:
        job, bill = await sync_to_async(_complete_job_and_bill_sync, thread_sensitive=True)(
            draft["operator_id"], draft
        )
    except ValidationError as exc:
        context.user_data.pop("op_complete", None)
        detail = " ".join(exc.messages)
        await context.bot.send_message(
            chat_id=chat_id,
            text=pick(lang, f"काम पूरा नहीं हो सका: {detail}", f"Could not complete job: {detail}"),
        )
        return ConversationHandler.END

    context.user_data.pop("op_complete", None)
    farmer = job.assignment.booking.farmer
    bill_total = await sync_to_async(lambda b: b.total, thread_sensitive=True)(bill)
    farmer_msg = await sync_to_async(job_completed, thread_sensitive=True)(
        job, bill, settings.UPI_VPA
    )

    log = await sync_to_async(notify, thread_sensitive=True)(
        farmer=farmer,
        template_key=f"job_completed:{job.pk}",
        text=farmer_msg,
        reply_markup=job_confirmation_keyboard(job.pk, farmer.preferred_language).to_dict(),
    )

    total_str = inr(bill_total)
    await context.bot.send_message(
        chat_id=chat_id,
        text=pick(
            lang,
            f"काम पूरा हुआ! बिल {bill.number} ({total_str}) बन गया।",
            f"Job completed! Bill {bill.number} ({total_str}) created.",
        ) + (pick(lang, " किसान को भेज दिया गया।", " Sent to the farmer.") if log.status == NotificationLog.Status.SENT else
             pick(lang, " किसान को संदेश नहीं भेजा जा सका।", " The farmer notification could not be delivered.")),
    )
    return ConversationHandler.END


async def complete_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    draft = context.user_data.get("op_complete")
    if not draft or "acres" not in draft:
        return ConversationHandler.END
    return await _finish_completion(update.effective_chat.id, context, draft)


async def complete_add_evidence(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    lang = operator_language(context)
    draft = context.user_data.get("op_complete")
    if not draft or "acres" not in draft:
        return ConversationHandler.END
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=pick(
            lang,
            "तैयार खेत की फ़ोटो भेजें या मीटर में शामिल गैर-बिल योग्य रुकावट के मिनट लिखें (0–1440), फिर 'हो गया' दबाएँ:",
            "Send a finished-field photo or type non-billable stoppage minutes included in the meter reading (0–1440), then tap 'Done':",
        ),
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton(pick(lang, "हो गया", "Done"), callback_data="ev:done")],
            [cancel_button(lang, "op:cancel")],
        ]),
    )
    return COMP_EVIDENCE


async def complete_receive_field_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    lang = operator_language(context)
    draft = context.user_data.get("op_complete")
    if not draft or "acres" not in draft:
        return ConversationHandler.END
    photo = await download_photo(update)
    if photo is None:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(lang, "फ़ोटो नहीं मिली। दूसरी फ़ोटो भेजें या रुकावट के मिनट लिखें:", "Could not read the photo. Send another or type stoppage minutes:"),
            reply_markup=operator_cancel_keyboard(lang),
        )
        return COMP_EVIDENCE
    draft["field_photo"] = photo
    return await _show_complete_summary(
        update.effective_chat.id, context, draft, evidence_done=True
    )


async def complete_receive_stoppage(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    lang = operator_language(context)
    draft = context.user_data.get("op_complete")
    if not draft or "acres" not in draft:
        return ConversationHandler.END
    minutes = parse_stoppage_minutes(update.effective_message.text)
    hours = Decimal(draft["end_reading"]) - Decimal(draft["start_reading"])
    if minutes is None or (draft.get("billing_unit") == "HOUR" and Decimal(minutes) > hours * 60):
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(lang, "कृपया 0 से 1440 के बीच रुकावट के मिनट लिखें:", "Please enter stoppage minutes between 0 and 1440:"),
            reply_markup=operator_cancel_keyboard(lang),
        )
        return COMP_EVIDENCE
    draft["stoppage_minutes"] = minutes
    return await _show_complete_summary(
        update.effective_chat.id, context, draft, evidence_done=True
    )


async def complete_evidence_done(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    return await complete_confirm(update, context)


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
        fallbacks=operator_fallbacks(),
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
                CallbackQueryHandler(complete_add_evidence, pattern=r"^ev:add$"),
                CallbackQueryHandler(complete_evidence_done, pattern=r"^ev:done$"),
            ],
            COMP_EVIDENCE: [
                CallbackQueryHandler(complete_evidence_done, pattern=r"^ev:done$"),
                MessageHandler(private_photo, complete_receive_field_photo),
                MessageHandler(private_text, complete_receive_stoppage),
            ],
            ConversationHandler.TIMEOUT: [TypeHandler(Update, timeout_operator_flow)],
        },
        fallbacks=operator_fallbacks(),
        allow_reentry=True,
        conversation_timeout=timedelta(minutes=settings.BOT_CONVERSATION_TIMEOUT_MINUTES),
    )
