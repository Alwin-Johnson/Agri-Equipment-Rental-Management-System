"""Farmer tool rental in the bot: request a tool for a date, see open requests and tools with the farmer.

Stateless: every step's buttons carry everything the next step needs (kind, start offset, days), so
no conversation state is kept and the confirm step re-checks the request. Callback prefix `trent:`.

    menu:tools                     kind screen (one button per kind with its rate and free count)
    trent:kind:<KIND>              start screen (Today / Tomorrow / Day after)
    trent:when:<KIND>:<OFF>        days screen (1, 2, 3, 5, 7)
    trent:days:<KIND>:<OFF>:<N>    confirm screen
    trent:save:<KIND>:<OFF>:<N>    save the request, then the done screen
    menu:mytools                   open requests (with Cancel) and tools currently with the farmer
    trent:cx:<ID>, trent:cxy:<ID>  cancel a request: ask, then yes
"""

from datetime import timedelta
from decimal import Decimal

from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.exceptions import ValidationError
from django.utils import timezone
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from bot.handlers.access import farmer_language, require_linked_farmer
from bot.handlers.start import PORTAL_EN, PORTAL_HI
from bot.keyboards import back_button
from bot.language import pick
from bot.services import identity
from bot.services.screen import show
from dashboard.templatetags.ks import inr
from notifications.farmer_updates import TOOL_KIND_NAMES
from operations.tool_requests import (
    DAY_CHOICES, cancel_request, farmer_tools, kinds_for_farmers, offer_for_kind, request_tool,
)

START_OFFSETS = (0, 1, 2)  # Today, Tomorrow, Day after
START_LABELS = (("आज", "Today"), ("कल", "Tomorrow"), ("परसों", "Day after"))


def _kind_name(kind: str, lang: str) -> str:
    hindi, english = TOOL_KIND_NAMES.get(kind, (kind, kind))
    return pick(lang, hindi, english)


def _start_date(offset: int):
    return timezone.localdate() + timedelta(days=offset)


def _date_text(day) -> str:
    return f"{day:%d/%m/%Y}"


def _kind_screen(offers, lang: str):
    rows = []
    for offer in offers:
        name = _kind_name(offer.kind, lang)
        rate = f"{inr(offer.daily_rate)}/{pick(lang, 'दिन', 'day')}"
        if offer.free_now:
            label = pick(lang, f"{name} · {rate} · {offer.free_now} उपलब्ध", f"{name} · {rate} · {offer.free_now} free")
        else:
            label = pick(lang, f"{name} · {rate} · अभी कोई खाली नहीं, बारी में जोड़ें",
                         f"{name} · {rate} · none free now, join the queue")
        rows.append([InlineKeyboardButton(label, callback_data=f"trent:kind:{offer.kind}")])
    rows.append([back_button(lang, "menu:home")])
    text = pick(
        lang,
        "कौन सा औज़ार चाहिए? अनुरोध भेजें, फिर दफ्तर पर आकर लें।",
        "Which tool do you need? Send a request, then collect it at the office.",
    )
    if not offers:
        text = pick(lang, "अभी कोई औज़ार किराए पर उपलब्ध नहीं है।", "No tools are available to rent right now.")
    return text, InlineKeyboardMarkup(rows)


def _start_screen(kind: str, lang: str):
    rows = []
    for offset, (hi, en) in zip(START_OFFSETS, START_LABELS):
        label = pick(lang, hi, en)
        rows.append([InlineKeyboardButton(
            f"{label} · {_date_text(_start_date(offset))}",
            callback_data=f"trent:when:{kind}:{offset}",
        )])
    rows.append([back_button(lang, "menu:tools")])
    return pick(lang, "किस तारीख से चाहिए?", "From which day do you need it?"), InlineKeyboardMarkup(rows)


def _days_screen(kind: str, offset: int, lang: str):
    buttons = [
        InlineKeyboardButton(pick(lang, f"{days} दिन", f"{days} day{'s' if days > 1 else ''}"),
                             callback_data=f"trent:days:{kind}:{offset}:{days}")
        for days in DAY_CHOICES
    ]
    rows = [buttons[:3], buttons[3:]]
    rows.append([back_button(lang, f"trent:kind:{kind}")])
    return pick(lang, "कितने दिन के लिए?", "For how many days?"), InlineKeyboardMarkup(rows)


def _confirm_screen(offer, kind: str, offset: int, days: int, lang: str):
    start = _start_date(offset)
    due = start + timedelta(days=days - 1)
    rent = Decimal(offer.daily_rate) * days
    lines = [
        pick(lang, "कृपया जाँच लें:", "Please check:"),
        pick(lang, f"औज़ार: {_kind_name(kind, lang)}", f"Tool: {_kind_name(kind, lang)}"),
        pick(lang, f"तारीख: {_date_text(start)} से {_date_text(due)} तक ({days} दिन)",
             f"Dates: {_date_text(start)} to {_date_text(due)} ({days} day{'s' if days > 1 else ''})"),
        pick(lang, f"अनुमानित किराया: {inr(rent)} ({inr(offer.daily_rate)} × {days} दिन)",
             f"Estimated rent: {inr(rent)} ({inr(offer.daily_rate)} × {days} days)"),
        pick(lang, f"{inr(offer.deposit)} जमा राशि दफ्तर पर दें; औज़ार लौटाने पर वापस मिलेगी।",
             f"{inr(offer.deposit)} deposit at the office; it is returned when you bring the tool back."),
        pick(lang, "देर से लौटाने पर हर दिन का किराया अलग से लगेगा।",
             "Each late day is charged extra at the daily rate."),
    ]
    address = (settings.BUSINESS_ADDRESS or "").strip()
    if address:
        lines.append(pick(lang, f"दफ्तर: {address}", f"Office: {address}"))
    rows = [
        [InlineKeyboardButton(pick(lang, "पक्का करें", "Confirm"), callback_data=f"trent:save:{kind}:{offset}:{days}")],
        [back_button(lang, f"trent:when:{kind}:{offset}")],
    ]
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def _done_screen(request, offer, lang: str):
    lines = [
        pick(lang, f"अनुरोध दर्ज हुआ (TR-{request.pk})।", f"Request recorded (TR-{request.pk})."),
        pick(lang, f"दफ्तर पर आकर {inr(offer.deposit)} जमा करें और औज़ार लें।",
             f"Come to the office, pay the {inr(offer.deposit)} deposit and collect the tool."),
    ]
    address = (settings.BUSINESS_ADDRESS or "").strip()
    if address:
        lines.append(pick(lang, f"दफ्तर: {address}", f"Office: {address}"))
    rows = [
        [InlineKeyboardButton(pick(lang, "मेरे औज़ार", "My tools"), callback_data="menu:mytools")],
        [back_button(lang, "menu:home")],
    ]
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def _my_tools_screen(data: dict, lang: str):
    lines = []
    buttons = []
    if data["requests"]:
        lines.append(pick(lang, "आपके अनुरोध:", "Your requests:"))
        for req in data["requests"]:
            lines.append(
                pick(lang,
                     f"• TR-{req.pk}: {_kind_name(req.kind, lang)}, {_date_text(req.start_date)} से {_date_text(req.due_back)} तक",
                     f"• TR-{req.pk}: {_kind_name(req.kind, lang)}, {_date_text(req.start_date)} to {_date_text(req.due_back)}")
            )
            buttons.append([InlineKeyboardButton(
                pick(lang, f"रद्द करें TR-{req.pk}", f"Cancel TR-{req.pk}"), callback_data=f"trent:cx:{req.pk}",
            )])
    if data["checkouts"]:
        lines.append(pick(lang, "अभी आपके पास:", "With you now:"))
        for item in data["checkouts"]:
            due = f"{item['due_back']:%d/%m/%Y}"
            if item["days_late"]:
                late = pick(lang,
                            f"{item['days_late']} दिन देर, देर शुल्क {inr(item['late_fee'])}",
                            f"{item['days_late']} day{'s' if item['days_late'] > 1 else ''} late, late fee {inr(item['late_fee'])}")
                lines.append(f"• {item['tool'].name}: {pick(lang, 'वापसी', 'due back')} {due} · {late}")
            else:
                lines.append(f"• {item['tool'].name}: {pick(lang, 'वापसी', 'due back')} {due}")
    if not lines:
        lines.append(pick(lang, "आपके पास कोई औज़ार या अनुरोध नहीं है।", "You have no tools or requests."))
    buttons.append([InlineKeyboardButton(pick(lang, "औज़ार किराए पर लें", "Rent a tool"), callback_data="menu:tools")])
    buttons.append([back_button(lang, "menu:home")])
    return "\n".join([pick(lang, "मेरे औज़ार", "My tools"), *lines]), InlineKeyboardMarkup(buttons)


async def _farmer_or_none(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Only linked farmers rent tools. Operators get the portal notice, as in the main menu."""
    account = await identity.get_linked_account(update.effective_chat.id)
    if account is not None and account[0] == "operator":
        language = context.user_data.get("lang") or getattr(update.effective_user, "language_code", None)
        await show(context, chat_id=update.effective_chat.id, text=pick(language, PORTAL_HI, PORTAL_EN))
        return None
    return await require_linked_farmer(update, context)


async def _render(context, chat_id: int, text_and_markup) -> None:
    text, markup = text_and_markup
    await show(context, chat_id=chat_id, text=text, reply_markup=markup)


async def tool_rent_action(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """menu:tools and every trent:kind / when / days / save callback."""
    query = update.callback_query
    await query.answer()
    farmer = await _farmer_or_none(update, context)
    if farmer is None:
        return
    lang = farmer_language(context)
    chat_id = update.effective_chat.id
    parts = query.data.split(":")

    if query.data == "menu:tools":
        offers = await sync_to_async(kinds_for_farmers, thread_sensitive=True)()
        await _render(context, chat_id, _kind_screen(offers, lang))
        return

    if parts[1] == "kind" and len(parts) == 3:
        await _render(context, chat_id, _start_screen(parts[2], lang))
        return

    if parts[1] == "when" and len(parts) == 4:
        await _render(context, chat_id, _days_screen(parts[2], int(parts[3]), lang))
        return

    if parts[1] in ("days", "save") and len(parts) == 5:
        kind, offset, days = parts[2], int(parts[3]), int(parts[4])
        offer = await sync_to_async(offer_for_kind, thread_sensitive=True)(kind)
        if offer is None or offset not in START_OFFSETS:
            await show(context, chat_id=chat_id,
                       text=pick(lang, "यह औज़ार अभी उपलब्ध नहीं है।", "That tool is not available right now."),
                       reply_markup=InlineKeyboardMarkup([[back_button(lang, "menu:tools")]]))
            return
        if parts[1] == "days":
            await _render(context, chat_id, _confirm_screen(offer, kind, offset, days, lang))
            return
        try:
            saved = await sync_to_async(request_tool, thread_sensitive=True)(
                farmer, kind, _start_date(offset), days,
            )
        except ValidationError as exc:
            await show(context, chat_id=chat_id, text=" ".join(exc.messages),
                       reply_markup=InlineKeyboardMarkup([[back_button(lang, "menu:tools")]]))
            return
        await _render(context, chat_id, _done_screen(saved, offer, lang))
        return

    await show(context, chat_id=chat_id, text=pick(lang, "यह बटन अब काम नहीं करता।", "That button is no longer active."),
               reply_markup=InlineKeyboardMarkup([[back_button(lang, "menu:home")]]))


async def my_tools_action(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """menu:mytools, trent:cx:<id> (ask to cancel) and trent:cxy:<id> (cancel)."""
    query = update.callback_query
    await query.answer()
    farmer = await _farmer_or_none(update, context)
    if farmer is None:
        return
    lang = farmer_language(context)
    chat_id = update.effective_chat.id
    parts = query.data.split(":")

    if query.data == "menu:mytools":
        data = await sync_to_async(farmer_tools, thread_sensitive=True)(farmer)
        await _render(context, chat_id, _my_tools_screen(data, lang))
        return

    if len(parts) == 3 and parts[1] in ("cx", "cxy") and parts[2].isdigit():
        request_id = int(parts[2])
        if parts[1] == "cx":
            await show(
                context, chat_id=chat_id,
                text=pick(lang, f"क्या आप अनुरोध TR-{request_id} रद्द करना चाहते हैं?",
                          f"Do you want to cancel request TR-{request_id}?"),
                reply_markup=InlineKeyboardMarkup([
                    [
                        InlineKeyboardButton(pick(lang, "हाँ", "Yes"), callback_data=f"trent:cxy:{request_id}"),
                        InlineKeyboardButton(pick(lang, "नहीं", "No"), callback_data="menu:mytools"),
                    ],
                    [back_button(lang, "menu:mytools")],
                ]),
            )
            return
        try:
            await sync_to_async(cancel_request, thread_sensitive=True)(farmer, request_id)
        except ValidationError:
            text = pick(lang, "यह अनुरोध रद्द नहीं किया जा सकता।", "This request cannot be cancelled.")
        else:
            text = pick(lang, f"अनुरोध TR-{request_id} रद्द कर दिया गया है।", f"Request TR-{request_id} has been cancelled.")
        await show(context, chat_id=chat_id, text=text, reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton(pick(lang, "मेरे औज़ार", "My tools"), callback_data="menu:mytools")],
            [back_button(lang, "menu:home")],
        ]))
        return

    await show(context, chat_id=chat_id, text=pick(lang, "यह बटन अब काम नहीं करता।", "That button is no longer active."),
               reply_markup=InlineKeyboardMarkup([[back_button(lang, "menu:home")]]))
