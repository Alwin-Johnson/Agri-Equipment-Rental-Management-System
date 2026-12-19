"""In-bot language selection: /language command, Language menu button and
English/हिन्दी choices during onboarding."""

from telegram import Update
from telegram.ext import ContextTypes

from bot.handlers.start import PORTAL_EN, PORTAL_HI, send_menu, send_onboarding
from bot.keyboards import language_keyboard, with_back
from bot.language import pick
from bot.services.screen import show
from bot.services import identity

CHOOSE_HI = "अपनी भाषा चुनें:"
CHOOSE_EN = "Choose your language:"

LANGUAGE_LABELS = {"English": "en", "हिन्दी": "hi"}


async def apply_language(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    language: str,
) -> None:
    """Store the explicit choice and refresh the user's current view immediately."""
    context.user_data["lang"] = language
    context.user_data["lang_explicit"] = language

    account = await identity.get_linked_account(chat_id)
    if account is None:
        await send_onboarding(context, chat_id, language)
        return

    role, record = account
    if role == "farmer":
        await identity.set_farmer_language(record.pk, language)
    await send_menu(context, chat_id, role, language)


async def language_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    language = context.user_data.get("lang") or (user.language_code if user else None)
    account = await identity.get_linked_account(update.effective_chat.id)
    if account and account[0] == "operator":
        await show(context,
            chat_id=update.effective_chat.id,
            text=pick(language, PORTAL_HI, PORTAL_EN),
        )
        return
    await show(context,
        chat_id=update.effective_chat.id,
        text=pick(language, CHOOSE_HI, CHOOSE_EN),
        reply_markup=with_back(language_keyboard(), language),
    )


async def handle_language_choice(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    await query.answer()
    language = "hi" if query.data == "lang:hi" else "en"
    await apply_language(context, update.effective_chat.id, language)


async def handle_language_button(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """English/हिन्दी text buttons on the onboarding reply keyboard."""
    text = (update.effective_message.text or "").strip()
    language = LANGUAGE_LABELS.get(text)
    if language is None:
        return
    await apply_language(context, update.effective_chat.id, language)
