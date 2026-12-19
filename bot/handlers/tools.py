"""Small-tool checkout, return and overdue reminders for linked operators."""

from datetime import date, datetime, timedelta
from decimal import Decimal

from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.exceptions import ValidationError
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
    operator_fallbacks,
    timeout_operator_flow,
)
from bot.handlers.start import start
from bot.keyboards import back_cancel_keyboard, cancel_button, operator_cancel_keyboard
from bot.language import pick
from bot.services.parsing import parse_custom_date, parse_nonnegative_decimal
from core.formatting import format_decimal
from core.models import Farmer, Operator
from core.phones import matching_mobile_numbers, normalize_indian_phone
from notifications.models import NotificationLog
from notifications.service import recently_notified, notify
from operations.models import Tool, ToolCheckout
from operations.tool_services import (
    active_checkouts,
    available_tools,
    checkout_tool,
    overdue_checkouts,
    return_preview,
    return_tool,
)

T_TOOL, T_FARMER, T_DUE, T_DUE_TEXT, T_COND, T_CONFIRM = range(6)
TI_PICK, TI_COND, TI_DAMAGE, TI_DAMAGE_TEXT, TI_CONFIRM = range(6, 11)


def _available_tools_sync() -> list[dict]:
    return [
        {
            "id": tool.pk,
            "name": tool.name,
            "kind": tool.get_kind_display(),
            "daily_rate": format_decimal(tool.daily_rate),
        }
        for tool in available_tools()
    ]


def _verify_tool_sync(tool_id: int) -> dict | None:
    tool = Tool.objects.filter(pk=tool_id, status=Tool.Status.AVAILABLE).first()
    if tool is None:
        return None
    return {
        "id": tool.pk,
        "name": tool.name,
        "kind": tool.get_kind_display(),
        "daily_rate": format_decimal(tool.daily_rate),
        "deposit": format_decimal(tool.deposit),
    }


def _find_farmers_sync(raw: str) -> list[dict]:
    query = (raw or "").strip()
    if not query:
        return []
    phone = normalize_indian_phone(query)
    farmers = Farmer.objects.all().order_by("name", "pk")
    if phone:
        farmers = matching_mobile_numbers(farmers, phone)
    else:
        farmers = farmers.filter(name__icontains=query)
    return [
        {"id": farmer.pk, "label": f"{farmer.name} ({farmer.phone})"}
        for farmer in farmers[:5]
    ]


def _verify_farmer_sync(farmer_id: int) -> str | None:
    farmer = Farmer.objects.filter(pk=farmer_id).first()
    return farmer.name if farmer else None


def _checkout_sync(
    operator_id: int, tool_id: int, farmer_id: int, due_back: str, condition_out: str, rate: str, deposit: str,
) -> tuple[str, str, str]:
    tool = Tool.objects.filter(pk=tool_id).first()
    farmer = Farmer.objects.filter(pk=farmer_id).first()
    if tool is None or farmer is None or not Operator.objects.filter(pk=operator_id, is_active=True).exists():
        raise ValidationError("The tool, farmer or operator is no longer available.")
    checkout = checkout_tool(
        tool=tool,
        farmer=farmer,
        due_back=date.fromisoformat(due_back),
        condition_out=condition_out,
        expected_rate=Decimal(rate),
        expected_deposit=Decimal(deposit),
    )
    return checkout.tool.name, farmer.name, format_decimal(checkout.deposit_collected)


def _active_checkouts_sync() -> list[dict]:
    return [
        {
            "id": checkout.pk,
            "label": f"{checkout.tool.name} · {checkout.farmer.name}",
            "due_back": checkout.due_back.strftime("%d/%m"),
        }
        for checkout in active_checkouts()
    ]


def _verify_checkout_sync(checkout_id: int) -> bool:
    return ToolCheckout.objects.filter(pk=checkout_id, returned_at__isnull=True).exists()


def _preview_sync(checkout_id: int, condition_in: str, damage: str) -> dict | None:
    checkout = (
        ToolCheckout.objects.filter(pk=checkout_id, returned_at__isnull=True)
        .select_related("tool", "farmer")
        .first()
    )
    if checkout is None:
        return None
    preview = return_preview(
        checkout,
        condition_in=condition_in,
        damage_deduction=Decimal(damage),
    )
    return {
        "rental_days": preview["rental_days"],
        "overdue_days": preview["overdue_days"],
        "rental_amount": format_decimal(preview["rental_amount"]),
        "late_amount": format_decimal(preview["late_amount"]),
        "daily_rate": format_decimal(preview["daily_rate"]),
        "damage": format_decimal(preview["damage_deduction"]),
        "deposit": format_decimal(preview["deposit_collected"]),
        "refundable": format_decimal(preview["refundable"]),
        "outstanding": format_decimal(preview["outstanding"]),
        "tool_name": checkout.tool.name,
        "farmer_name": checkout.farmer.name,
        "returned_at": preview["returned_at"].isoformat(),
    }


def _return_sync(
    operator_id: int, checkout_id: int, condition_in: str, damage: str, returned_at: str | None
) -> tuple[str, str, str]:
    checkout = (
        ToolCheckout.objects.filter(pk=checkout_id, returned_at__isnull=True)
        .select_related("tool")
        .first()
    )
    if checkout is None or not Operator.objects.filter(pk=operator_id, is_active=True).exists():
        raise ValidationError("This checkout or operator is no longer available.")
    returned, bill = return_tool(
        checkout=checkout,
        condition_in=condition_in,
        damage_deduction=Decimal(damage),
        returned_at=datetime.fromisoformat(returned_at) if returned_at else None,
    )
    return returned.tool.name, format_decimal(returned.deposit_refunded), bill.number if bill else ""


def _overdue_sync() -> list[dict]:
    today = timezone.localdate()
    return [
        {
            "id": checkout.pk,
            "tool": checkout.tool.name,
            "farmer": checkout.farmer.name,
            "days": (today - checkout.due_back).days,
        }
        for checkout in overdue_checkouts()
    ]


def _send_reminder_sync(checkout_id: int) -> str:
    checkout = (
        overdue_checkouts().filter(pk=checkout_id)
        .select_related("tool", "farmer")
        .first()
    )
    if checkout is None:
        return "invalid"
    farmer = checkout.farmer
    # Use the exact key notify() records so repeat reminders are actually suppressed.
    if recently_notified(farmer, f"tool_overdue:{checkout_id}", timedelta(days=1)):
        return "recent"
    days = max(0, (timezone.localdate() - checkout.due_back).days)
    text = pick(
        farmer.preferred_language,
        f"नमस्ते {farmer.name}, {checkout.tool.name} {days} दिन देरी से है। कृपया वापस करें।",
        f"Hello {farmer.name}, the {checkout.tool.name} is {days} days overdue. Please return it.",
    )
    log = notify(farmer=farmer, template_key=f"tool_overdue:{checkout_id}", text=text)
    return log.status


async def tool_out_entry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    operator = await require_linked_operator(update, context)
    if operator is None:
        return ConversationHandler.END
    lang = operator_language(context)
    tools = await sync_to_async(_available_tools_sync, thread_sensitive=True)()
    if not tools:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(lang, "अभी कोई उपकरण उपलब्ध नहीं है।", "No tools are available right now."),
        )
        return ConversationHandler.END

    context.user_data["op_tool_out"] = {"operator_id": operator.pk}
    rows = [
        [InlineKeyboardButton(
            f"{item['name']} ({item['kind']}) · ₹{item['daily_rate']}/{pick(lang, 'दिन', 'day')}",
            callback_data=f"tool:out:t:{item['id']}",
        )]
        for item in tools
    ]
    rows.append([cancel_button(lang, "op:cancel")])
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=pick(lang, "कौन सा उपकरण बाहर देना है?", "Which tool should be checked out?"),
        reply_markup=InlineKeyboardMarkup(rows),
    )
    return T_TOOL


async def tool_out_pick_tool(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    lang = operator_language(context)
    draft = context.user_data.get("op_tool_out")
    if not draft:
        return ConversationHandler.END
    tool_id = int(query.data.split(":")[3])
    tool = await sync_to_async(_verify_tool_sync, thread_sensitive=True)(tool_id)
    if tool is None:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(lang, "यह उपकरण अभी उपलब्ध नहीं है।", "This tool is not available."),
        )
        return ConversationHandler.END
    draft.update(tool)
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=pick(
            lang,
            "किसान का फ़ोन नंबर या नाम लिखें:",
            "Type the farmer's phone number or name:",
        ),
        reply_markup=operator_cancel_keyboard(lang),
    )
    return T_FARMER


async def tool_out_find_farmer(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    lang = operator_language(context)
    draft = context.user_data.get("op_tool_out")
    if not draft or "id" not in draft:
        return ConversationHandler.END
    matches = await sync_to_async(_find_farmers_sync, thread_sensitive=True)(
        update.effective_message.text
    )
    if not matches:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(lang, "कोई किसान नहीं मिला। फ़ोन नंबर या नाम दोबारा लिखें:", "No farmer found. Type a phone number or name again:"),
            reply_markup=operator_cancel_keyboard(lang),
        )
        return T_FARMER
    rows = [
        [InlineKeyboardButton(item["label"], callback_data=f"tool:out:f:{item['id']}")]
        for item in matches
    ]
    rows.append([cancel_button(lang, "op:cancel")])
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=pick(lang, "किसान चुनें:", "Choose the farmer:"),
        reply_markup=InlineKeyboardMarkup(rows),
    )
    return T_FARMER


async def tool_out_pick_farmer(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    lang = operator_language(context)
    draft = context.user_data.get("op_tool_out")
    if not draft or "id" not in draft:
        return ConversationHandler.END
    farmer_id = int(query.data.split(":")[3])
    name = await sync_to_async(_verify_farmer_sync, thread_sensitive=True)(farmer_id)
    if name is None:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(lang, "यह किसान नहीं मिला।", "That farmer was not found."),
        )
        return ConversationHandler.END
    draft["farmer_id"] = farmer_id
    draft["farmer_name"] = name
    rows = [
        [
            InlineKeyboardButton(pick(lang, "कल", "Tomorrow"), callback_data="tool:out:due:1"),
            InlineKeyboardButton(pick(lang, "3 दिन", "3 days"), callback_data="tool:out:due:3"),
            InlineKeyboardButton(pick(lang, "7 दिन", "7 days"), callback_data="tool:out:due:7"),
        ],
        [InlineKeyboardButton(pick(lang, "तारीख लिखें", "Type a date"), callback_data="tool:out:due:custom")],
        [cancel_button(lang, "op:cancel")],
    ]
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=pick(lang, "वापसी की तारीख चुनें:", "Choose the due-back date:"),
        reply_markup=InlineKeyboardMarkup(rows),
    )
    return T_DUE


async def tool_out_pick_due(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    lang = operator_language(context)
    draft = context.user_data.get("op_tool_out")
    if not draft or "farmer_id" not in draft:
        return ConversationHandler.END
    choice = query.data.split(":")[3]
    if choice == "custom":
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(lang, "तारीख लिखें (जैसे 22/12 या 22/12/26):", "Type a date (for example 22/12 or 22/12/26):"),
            reply_markup=operator_cancel_keyboard(lang),
        )
        return T_DUE_TEXT

    due = timezone.localdate() + timedelta(days=int(choice))
    draft["due_back"] = due.isoformat()
    return await _prompt_condition_out(update.effective_chat.id, context, draft)


async def tool_out_receive_due_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    lang = operator_language(context)
    draft = context.user_data.get("op_tool_out")
    if not draft or "farmer_id" not in draft:
        return ConversationHandler.END
    today = timezone.localdate()
    due = parse_custom_date(update.effective_message.text, today)
    if due is None or due < today:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(lang, "कृपया आज या बाद की सही तारीख लिखें:", "Please type a valid date today or later:"),
            reply_markup=operator_cancel_keyboard(lang),
        )
        return T_DUE_TEXT
    draft["due_back"] = due.isoformat()
    return await _prompt_condition_out(update.effective_chat.id, context, draft)


async def _prompt_condition_out(chat_id: int, context: ContextTypes.DEFAULT_TYPE, draft: dict) -> int:
    lang = operator_language(context)
    rows = [
        [InlineKeyboardButton(pick(lang, "छोड़ें", "Skip"), callback_data="tool:out:cond:skip")],
        [cancel_button(lang, "op:cancel")],
    ]
    await context.bot.send_message(
        chat_id=chat_id,
        text=pick(lang, "उपकरण की शुरुआती हालत लिखें (या छोड़ें):", "Type the tool's starting condition (or skip):"),
        reply_markup=InlineKeyboardMarkup(rows),
    )
    return T_COND


async def tool_out_skip_condition(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    draft = context.user_data.get("op_tool_out")
    if not draft or "due_back" not in draft:
        return ConversationHandler.END
    draft["condition_out"] = ""
    return await _show_checkout_summary(update.effective_chat.id, context, draft)


async def tool_out_receive_condition(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    draft = context.user_data.get("op_tool_out")
    if not draft or "due_back" not in draft:
        return ConversationHandler.END
    draft["condition_out"] = (update.effective_message.text or "").strip()[:300]
    return await _show_checkout_summary(update.effective_chat.id, context, draft)


async def _show_checkout_summary(chat_id: int, context: ContextTypes.DEFAULT_TYPE, draft: dict) -> int:
    lang = operator_language(context)
    due = date.fromisoformat(draft["due_back"]).strftime("%d/%m/%Y")
    condition = draft.get("condition_out") or pick(lang, "—", "—")
    text = pick(
        lang,
        f"उपकरण बाहर देने की जांच करें:\n"
        f"उपकरण: {draft['name']} ({draft['kind']}) | किसान: {draft['farmer_name']}\n"
        f"दर: ₹{draft['daily_rate']}/दिन | जमा: ₹{draft['deposit']}\n"
        f"वापसी: {due} | हालत: {condition}\n"
        f"शर्तें: ₹{draft['daily_rate']}/दिन; ₹{draft['deposit']} जमा; "
        f"देरी पर उसी दर से शुल्क; नुकसान जमा से काटा जाएगा।",
        f"Check the checkout:\n"
        f"Tool: {draft['name']} ({draft['kind']}) | Farmer: {draft['farmer_name']}\n"
        f"Rate: ₹{draft['daily_rate']}/day | Deposit: ₹{draft['deposit']}\n"
        f"Due back: {due} | Condition: {condition}\n"
        f"Terms: ₹{draft['daily_rate']}/day; ₹{draft['deposit']} deposit; "
        f"late charge at the same daily rate; damage deducted from deposit.",
    )
    rows = [
        [InlineKeyboardButton(pick(lang, "हाँ, बाहर दें", "Yes, check out"), callback_data="tool:out:confirm")],
        *back_cancel_keyboard(lang, "tool:out:back").inline_keyboard,
    ]
    await context.bot.send_message(chat_id=chat_id, text=text, reply_markup=InlineKeyboardMarkup(rows))
    return T_CONFIRM


async def tool_out_back(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    draft = context.user_data.get("op_tool_out")
    if not draft or "due_back" not in draft:
        return ConversationHandler.END
    return await _prompt_condition_out(update.effective_chat.id, context, draft)


async def tool_out_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    lang = operator_language(context)
    draft = context.user_data.get("op_tool_out")
    if not draft or "due_back" not in draft:
        return ConversationHandler.END
    args = (
        draft["operator_id"],
        draft["id"],
        draft["farmer_id"],
        draft["due_back"],
        draft.get("condition_out", ""),
        draft["daily_rate"], draft["deposit"],
    )
    # Clear the draft before the write so a double tap cannot check out twice.
    context.user_data.pop("op_tool_out", None)
    try:
        tool_name, farmer_name, deposit = await sync_to_async(
            _checkout_sync, thread_sensitive=True
        )(*args)
    except ValidationError as exc:
        detail = " ".join(exc.messages)
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(lang, f"उपकरण बाहर नहीं दिया जा सका: {detail}", f"Could not check out tool: {detail}"),
        )
        return ConversationHandler.END

    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=pick(
            lang,
            f"{tool_name} {farmer_name} को दिया गया। जमा ₹{deposit} दर्ज की गई।",
            f"{tool_name} checked out to {farmer_name}. Deposit ₹{deposit} recorded.",
        ),
    )
    await start(update, context)
    return ConversationHandler.END


async def tool_in_entry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    operator = await require_linked_operator(update, context)
    if operator is None:
        return ConversationHandler.END
    lang = operator_language(context)
    checkouts = await sync_to_async(_active_checkouts_sync, thread_sensitive=True)()
    if not checkouts:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(lang, "वापस करने के लिए कोई उपकरण नहीं है।", "No tools are out for return."),
        )
        return ConversationHandler.END

    context.user_data["op_tool_in"] = {"operator_id": operator.pk}
    rows = [
        [InlineKeyboardButton(f"{item['label']} · {pick(lang, 'देय', 'Due')} {item['due_back']}", callback_data=f"tool:in:pick:{item['id']}")]
        for item in checkouts
    ]
    rows.append([cancel_button(lang, "op:cancel")])
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=pick(lang, "कौन सा उपकरण वापस आया?", "Which tool is being returned?"),
        reply_markup=InlineKeyboardMarkup(rows),
    )
    return TI_PICK


async def tool_in_pick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    lang = operator_language(context)
    draft = context.user_data.get("op_tool_in")
    if not draft:
        return ConversationHandler.END
    checkout_id = int(query.data.split(":")[3])
    valid = await sync_to_async(_verify_checkout_sync, thread_sensitive=True)(checkout_id)
    if not valid:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(lang, "यह उपकरण पहले ही वापस आ चुका है।", "This tool has already been returned."),
        )
        return ConversationHandler.END
    draft["checkout_id"] = checkout_id
    rows = [
        [InlineKeyboardButton(pick(lang, "छोड़ें", "Skip"), callback_data="tool:in:cond:skip")],
        [cancel_button(lang, "op:cancel")],
    ]
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=pick(lang, "वापसी की हालत लिखें (या छोड़ें):", "Type the return condition (or skip):"),
        reply_markup=InlineKeyboardMarkup(rows),
    )
    return TI_COND


async def tool_in_skip_condition(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    draft = context.user_data.get("op_tool_in")
    if not draft or "checkout_id" not in draft:
        return ConversationHandler.END
    draft["condition_in"] = ""
    return await _prompt_damage(update.effective_chat.id, context)


async def tool_in_receive_condition(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    draft = context.user_data.get("op_tool_in")
    if not draft or "checkout_id" not in draft:
        return ConversationHandler.END
    draft["condition_in"] = (update.effective_message.text or "").strip()[:300]
    return await _prompt_damage(update.effective_chat.id, context)


async def _prompt_damage(chat_id: int, context: ContextTypes.DEFAULT_TYPE) -> int:
    lang = operator_language(context)
    rows = [
        [InlineKeyboardButton(pick(lang, "कोई नुकसान नहीं", "No damage"), callback_data="tool:in:dam:none")],
        [InlineKeyboardButton(pick(lang, "नुकसान की राशि लिखें", "Type damage amount"), callback_data="tool:in:dam:type")],
        [cancel_button(lang, "op:cancel")],
    ]
    await context.bot.send_message(
        chat_id=chat_id,
        text=pick(lang, "क्या उपकरण को नुकसान हुआ?", "Was there any damage to the tool?"),
        reply_markup=InlineKeyboardMarkup(rows),
    )
    return TI_DAMAGE


async def tool_in_no_damage(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    draft = context.user_data.get("op_tool_in")
    if not draft or "checkout_id" not in draft:
        return ConversationHandler.END
    draft["damage"] = "0"
    return await _show_return_preview(update.effective_chat.id, context, draft)


async def tool_in_damage_type_entry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    draft = context.user_data.get("op_tool_in")
    if not draft or "checkout_id" not in draft:
        return ConversationHandler.END
    lang = operator_language(context)
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=pick(lang, "नुकसान की राशि लिखें (जमा से अधिक होने पर सीमित कर दी जाएगी):", "Type the damage amount (capped at the deposit):"),
        reply_markup=operator_cancel_keyboard(lang),
    )
    return TI_DAMAGE_TEXT


async def tool_in_receive_damage(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    lang = operator_language(context)
    draft = context.user_data.get("op_tool_in")
    if not draft or "checkout_id" not in draft:
        return ConversationHandler.END
    damage = parse_nonnegative_decimal(update.effective_message.text)
    if damage is None:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(lang, "कृपया 0 या उससे अधिक सही राशि लिखें:", "Please type a valid amount of 0 or more:"),
            reply_markup=operator_cancel_keyboard(lang),
        )
        return TI_DAMAGE_TEXT
    draft["damage"] = str(damage)
    return await _show_return_preview(update.effective_chat.id, context, draft)


async def _show_return_preview(chat_id: int, context: ContextTypes.DEFAULT_TYPE, draft: dict) -> int:
    lang = operator_language(context)
    try:
        preview = await sync_to_async(_preview_sync, thread_sensitive=True)(
            draft["checkout_id"], draft.get("condition_in", ""), draft.get("damage", "0")
        )
    except ValidationError as exc:
        detail = " ".join(exc.messages)
        await context.bot.send_message(chat_id=chat_id, text=pick(lang, f"हिसाब नहीं बन सका: {detail}", f"Could not calculate the return: {detail}"))
        return ConversationHandler.END
    if preview is None:
        await context.bot.send_message(
            chat_id=chat_id,
            text=pick(lang, "यह उपकरण पहले ही वापस आ चुका है।", "This tool has already been returned."),
        )
        return ConversationHandler.END

    draft["preview"] = preview
    lines_hi = [
        "वापसी का हिसाब जांचें:",
        f"उपकरण: {preview['tool_name']} | किसान: {preview['farmer_name']}",
        f"किराया: {preview['rental_days']} दिन × ₹{preview['daily_rate']} = ₹{preview['rental_amount']}",
        f"देरी: {preview['overdue_days']} दिन × ₹{preview['daily_rate']} = ₹{preview['late_amount']}",
        f"नुकसान की कटौती: ₹{preview['damage']}",
        f"जमा: ₹{preview['deposit']}",
        f"वापस करने योग्य जमा (किसान को): ₹{preview['refundable']}",
        f"देय किराया + देरी: ₹{preview['outstanding']}",
    ]
    lines_en = [
        "Check the return calculation:",
        f"Tool: {preview['tool_name']} | Farmer: {preview['farmer_name']}",
        f"Rental: {preview['rental_days']} days × ₹{preview['daily_rate']} = ₹{preview['rental_amount']}",
        f"Late: {preview['overdue_days']} days × ₹{preview['daily_rate']} = ₹{preview['late_amount']}",
        f"Damage deduction: ₹{preview['damage']}",
        f"Deposit collected: ₹{preview['deposit']}",
        f"Refundable deposit (to farmer): ₹{preview['refundable']}",
        f"Outstanding rent + late charge: ₹{preview['outstanding']}",
    ]
    rows = [
        [InlineKeyboardButton(pick(lang, "हाँ, वापस लें", "Yes, return"), callback_data="tool:in:confirm")],
        *back_cancel_keyboard(lang, "tool:in:back").inline_keyboard,
    ]
    await context.bot.send_message(
        chat_id=chat_id,
        text=pick(lang, "\n".join(lines_hi), "\n".join(lines_en)),
        reply_markup=InlineKeyboardMarkup(rows),
    )
    return TI_CONFIRM


async def tool_in_back(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    draft = context.user_data.get("op_tool_in")
    if not draft or "checkout_id" not in draft:
        return ConversationHandler.END
    draft.pop("preview", None)
    return await _prompt_damage(update.effective_chat.id, context)


async def tool_in_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    lang = operator_language(context)
    draft = context.user_data.get("op_tool_in")
    if not draft or "checkout_id" not in draft:
        return ConversationHandler.END
    args = (
        draft["operator_id"],
        draft["checkout_id"],
        draft.get("condition_in", ""),
        draft.get("damage", "0"),
        draft.get("preview", {}).get("returned_at"),
    )
    # Drop the draft before the write; duplicate taps are rejected by the service.
    context.user_data.pop("op_tool_in", None)
    try:
        tool_name, refundable, bill_number = await sync_to_async(
            _return_sync, thread_sensitive=True
        )(*args)
    except ValidationError as exc:
        detail = " ".join(exc.messages)
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(lang, f"उपकरण वापस नहीं हो सका: {detail}", f"Could not return tool: {detail}"),
        )
        return ConversationHandler.END

    text = pick(
        lang,
        f"{tool_name} वापस आ गया। किसान को ₹{refundable} जमा वापस करने योग्य है।",
        f"{tool_name} returned. ₹{refundable} deposit is refundable to the farmer.",
    )
    if bill_number:
        text += "\n" + pick(lang, f"बिल {bill_number} बन गया।", f"Bill {bill_number} was created.")
    await context.bot.send_message(chat_id=update.effective_chat.id, text=text)
    await start(update, context)
    return ConversationHandler.END


async def show_overdue_tools(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Read-only list of overdue tool checkouts with a reminder button per row."""
    operator = await require_linked_operator(update, context)
    if operator is None:
        return
    lang = operator_language(context)
    rows_data = await sync_to_async(_overdue_sync, thread_sensitive=True)()
    if not rows_data:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(lang, "कोई लेट उपकरण नहीं है।", "No overdue tools."),
        )
        return

    lines = [pick(lang, "लेट उपकरण:", "Overdue tools:")]
    keyboard_rows = []
    for item in rows_data:
        lines.append(pick(
            lang,
            f"• {item['tool']} | {item['farmer']} | {item['days']} दिन देरी",
            f"• {item['tool']} | {item['farmer']} | {item['days']} days late",
        ))
        keyboard_rows.append([
            InlineKeyboardButton(
                pick(lang, "रिमाइंडर भेजें", "Send reminder"),
                callback_data=f"tool:remind:{item['id']}",
            )
        ])
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text="\n".join(lines),
        reply_markup=InlineKeyboardMarkup(keyboard_rows),
    )


async def overdue_remind_action(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    operator = await require_linked_operator(update, context)
    if operator is None:
        return
    lang = operator_language(context)
    checkout_id = int(query.data.split(":")[2])
    outcome = await sync_to_async(_send_reminder_sync, thread_sensitive=True)(
        checkout_id
    )
    if outcome == "invalid":
        text = pick(lang, "यह उपकरण अब लेट नहीं है या वापस आ चुका है।", "This tool is no longer overdue or has been returned.")
    elif outcome == "recent":
        text = pick(lang, "हाल ही में रिमाइंडर भेजने की कोशिश की गई है।", "A reminder was attempted recently.")
    elif outcome == NotificationLog.Status.SENT:
        text = pick(lang, "किसान को रिमाइंडर भेजा गया।", "Reminder sent to the farmer.")
    else:
        text = pick(
            lang,
            f"रिमाइंडर दर्ज किया गया पर भेजा नहीं जा सका (स्थिति: {outcome})।",
            f"Reminder recorded but not delivered (status: {outcome}).",
        )
    await context.bot.send_message(chat_id=update.effective_chat.id, text=text)


def tool_out_conversation_handler() -> ConversationHandler:
    private_text = filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE
    return ConversationHandler(
        entry_points=[CallbackQueryHandler(tool_out_entry, pattern=r"^menu:tool_out$")],
        states={
            T_TOOL: [CallbackQueryHandler(tool_out_pick_tool, pattern=r"^tool:out:t:\d+$")],
            T_FARMER: [
                CallbackQueryHandler(tool_out_pick_farmer, pattern=r"^tool:out:f:\d+$"),
                MessageHandler(private_text, tool_out_find_farmer),
            ],
            T_DUE: [CallbackQueryHandler(tool_out_pick_due, pattern=r"^tool:out:due:(?:\d+|custom)$")],
            T_DUE_TEXT: [MessageHandler(private_text, tool_out_receive_due_text)],
            T_COND: [
                CallbackQueryHandler(tool_out_skip_condition, pattern=r"^tool:out:cond:skip$"),
                MessageHandler(private_text, tool_out_receive_condition),
            ],
            T_CONFIRM: [
                CallbackQueryHandler(tool_out_confirm, pattern=r"^tool:out:confirm$"),
                CallbackQueryHandler(tool_out_back, pattern=r"^tool:out:back$"),
            ],
            ConversationHandler.TIMEOUT: [TypeHandler(Update, timeout_operator_flow)],
        },
        fallbacks=operator_fallbacks(),
        allow_reentry=True,
        conversation_timeout=timedelta(minutes=settings.BOT_CONVERSATION_TIMEOUT_MINUTES),
    )


def tool_in_conversation_handler() -> ConversationHandler:
    private_text = filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE
    return ConversationHandler(
        entry_points=[CallbackQueryHandler(tool_in_entry, pattern=r"^menu:tool_in$")],
        states={
            TI_PICK: [CallbackQueryHandler(tool_in_pick, pattern=r"^tool:in:pick:\d+$")],
            TI_COND: [
                CallbackQueryHandler(tool_in_skip_condition, pattern=r"^tool:in:cond:skip$"),
                MessageHandler(private_text, tool_in_receive_condition),
            ],
            TI_DAMAGE: [
                CallbackQueryHandler(tool_in_no_damage, pattern=r"^tool:in:dam:none$"),
                CallbackQueryHandler(tool_in_damage_type_entry, pattern=r"^tool:in:dam:type$"),
            ],
            TI_DAMAGE_TEXT: [MessageHandler(private_text, tool_in_receive_damage)],
            TI_CONFIRM: [
                CallbackQueryHandler(tool_in_confirm, pattern=r"^tool:in:confirm$"),
                CallbackQueryHandler(tool_in_back, pattern=r"^tool:in:back$"),
            ],
            ConversationHandler.TIMEOUT: [TypeHandler(Update, timeout_operator_flow)],
        },
        fallbacks=operator_fallbacks(),
        allow_reentry=True,
        conversation_timeout=timedelta(minutes=settings.BOT_CONVERSATION_TIMEOUT_MINUTES),
    )
