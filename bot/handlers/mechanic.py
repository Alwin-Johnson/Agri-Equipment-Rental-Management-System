"""Mechanic acknowledgement of a breakdown alert ("On my way"). Only linked active mechanics may tap it."""

from asgiref.sync import sync_to_async
from telegram import Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from bot.language import pick
from operations.mechanic_alerts import acknowledge_breakdown, mechanic_alert_text

NOT_MECHANIC_HI = "यह बटन केवल पंजीकृत मैकेनिक इस्तेमाल कर सकते हैं।"
NOT_MECHANIC_EN = "Only linked KhetSaathi mechanics can use this button."
MISSING_HI = "यह खराबी अब दर्ज नहीं है।"
MISSING_EN = "This breakdown is no longer on record."
CLOSED_HI = "यह खराबी पहले ही ठीक हो चुकी है।"
CLOSED_EN = "This breakdown is already marked fixed."
TAKEN_HI = "{name} द्वारा पहले ही स्वीकार किया जा चुका है।"
TAKEN_EN = "Already taken by {name}."
YOURS_HI = "आप यह पहले ही स्वीकार कर चुके हैं।"
YOURS_EN = "You have already acknowledged this."
DONE_HI = "धन्यवाद। आपका नाम दर्ज कर लिया गया है।"
DONE_EN = "Thanks. Your name is recorded."


async def breakdown_ack_action(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle brk:ack:<breakdown id>. The first linked mechanic to tap wins."""
    query = update.callback_query
    chat_id = query.message.chat_id if query.message else update.effective_chat.id
    language = update.effective_user.language_code if update.effective_user else None

    _, _, raw_id = query.data.split(":")
    result = await sync_to_async(acknowledge_breakdown, thread_sensitive=True)(int(raw_id), chat_id)

    if result.outcome == "not_mechanic":
        await query.answer(pick(language, NOT_MECHANIC_HI, NOT_MECHANIC_EN), show_alert=True)
        return
    if result.outcome == "missing":
        await query.answer(pick(language, MISSING_HI, MISSING_EN), show_alert=True)
        return
    if result.outcome == "closed":
        await query.answer(pick(language, CLOSED_HI, CLOSED_EN), show_alert=True)
        return

    breakdown = result.breakdown
    if result.outcome == "already_yours":
        await query.answer(pick(language, YOURS_HI, YOURS_EN), show_alert=True)
    elif result.outcome == "taken":
        name = result.mechanic.name
        await query.answer(pick(language, TAKEN_HI, TAKEN_EN).format(name=name), show_alert=True)
    else:
        await query.answer(pick(language, DONE_HI, DONE_EN))

    # The alert text already ends with "Acknowledged by …" once acknowledged. Drop the button on the tapped copy.
    text = await sync_to_async(mechanic_alert_text, thread_sensitive=True)(breakdown)
    try:
        await query.edit_message_text(text=text, reply_markup=None)
    except TelegramError:
        pass
