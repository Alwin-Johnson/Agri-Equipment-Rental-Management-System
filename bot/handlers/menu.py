"""Role-menu button callbacks. Unimplemented features reply "coming soon"."""

from telegram import Update
from telegram.ext import ContextTypes

from bot.handlers.language import CHOOSE_EN, CHOOSE_HI
from bot.handlers.start import welcome_text
from bot.keyboards import language_keyboard
from bot.language import pick

COMING_SOON_HI = "यह सुविधा जल्द आ रही है।"
COMING_SOON_EN = "This feature is coming soon."


async def menu_action(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()

    user = update.effective_user
    language = context.user_data.get("lang") or (user.language_code if user else None)
    chat_id = update.effective_chat.id

    if query.data == "menu:language":
        await context.bot.send_message(
            chat_id=chat_id,
            text=pick(language, CHOOSE_HI, CHOOSE_EN),
            reply_markup=language_keyboard(),
        )
        return

    if query.data == "menu:help":
        text = welcome_text(language)
    else:
        text = pick(language, COMING_SOON_HI, COMING_SOON_EN)

    await context.bot.send_message(chat_id=chat_id, text=text)
