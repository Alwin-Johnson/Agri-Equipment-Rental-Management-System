"""Public /start and /help handlers. Private chats only (enforced at registration)."""

from telegram import Update
from telegram.ext import ContextTypes

WELCOME_HI = (
    "खेतसाथी (KhetSaathi) में आपका स्वागत है! "
    "कृषि उपकरण किराए पर लेने का अनुरोध करें, बुकिंग की स्थिति देखें "
    "और अपडेट पाएँ — सीधे टेलीग्राम पर। "
    "मदद के लिए /help भेजें।"
)

WELCOME_EN = (
    "Welcome to KhetSaathi! "
    "Request farm equipment rentals, track your bookings, "
    "and get updates right here in Telegram. "
    "Send /help for details."
)


def welcome_text(language_code: str | None) -> str:
    """Pick the welcome language from the Telegram user's language_code."""
    if language_code and language_code.lower().startswith("hi"):
        return WELCOME_HI
    return WELCOME_EN


async def _send_welcome(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=welcome_text(user.language_code if user else None),
    )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _send_welcome(update, context)


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _send_welcome(update, context)
