"""Resolve linked accounts and the language used by their conversations."""

from telegram import Update
from telegram.ext import ContextTypes

from bot.handlers.start import send_onboarding
from bot.language import pick
from bot.services import identity
from core.models import Farmer, Operator


def farmer_language(context: ContextTypes.DEFAULT_TYPE) -> str:
    return context.user_data.get("lang") or Farmer.Language.HINDI


def operator_language(context: ContextTypes.DEFAULT_TYPE) -> str:
    return context.user_data.get("lang_explicit") or context.user_data.get("lang") or "hi"


async def require_linked_farmer(
    update: Update, context: ContextTypes.DEFAULT_TYPE, *, role_error: tuple[str, str] | None = None,
) -> Farmer | None:
    chat_id = update.effective_chat.id
    user = update.effective_user
    telegram_language = user.language_code if user else None
    account = await identity.get_linked_account(chat_id)
    if account is None or (account[0] != "farmer" and role_error is None):
        await send_onboarding(context, chat_id, telegram_language)
        return None
    if account[0] != "farmer":
        lang = context.user_data.get("lang") or telegram_language or "hi"
        await context.bot.send_message(chat_id=chat_id, text=pick(lang, *role_error))
        return None
    _, farmer = account
    context.user_data["lang"] = (
        context.user_data.get("lang_explicit") or farmer.preferred_language or Farmer.Language.HINDI
    )
    return farmer


async def require_linked_operator(update: Update, context: ContextTypes.DEFAULT_TYPE) -> Operator | None:
    chat_id = update.effective_chat.id
    user = update.effective_user
    telegram_language = user.language_code if user else None
    account = await identity.get_linked_account(chat_id)
    if account is None:
        await send_onboarding(context, chat_id, telegram_language)
        return None
    if account[0] != "operator":
        lang = context.user_data.get("lang") or telegram_language or "hi"
        await context.bot.send_message(
            chat_id=chat_id,
            text=pick(lang, "यह विकल्प केवल ऑपरेटर के लिए है।", "This option is only for operators."),
        )
        return None
    context.user_data["lang"] = (
        context.user_data.get("lang_explicit") or context.user_data.get("lang") or telegram_language or "hi"
    )
    return account[1]
