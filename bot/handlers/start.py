"""Public /start and /help handlers. Private chats only (enforced at registration)."""

import re

from telegram import ReplyKeyboardRemove, Update
from telegram.ext import ContextTypes, filters

from bot.keyboards import farmer_menu, share_contact_keyboard
from bot.language import pick
from bot.services import identity
from bot.services.screen import show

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

SHARE_PHONE_HI = "अपना खाता खोजने के लिए नीचे दिए गए बटन पर टैप करके अपना फ़ोन नंबर साझा करें।"
SHARE_PHONE_EN = "Tap the button below to share your phone number so we can find your account."

CONTACT_REQUEST_HI = (
    f"खेतसाथी में आपका स्वागत है!\n{SHARE_PHONE_HI}\n{SHARE_PHONE_EN}\n"
    "खाता न होने पर कृपया किराया स्टाफ़ से संपर्क करें।"
)
CONTACT_REQUEST_EN = (
    f"Welcome to KhetSaathi!\n{SHARE_PHONE_EN}\n{SHARE_PHONE_HI}\n"
    "If you don't have an account yet, please contact our rental staff."
)

MENU_PROMPT_HI = "आप क्या करना चाहेंगे?"
MENU_PROMPT_EN = "What would you like to do?"
PORTAL_HI = "ऑपरेटर का काम अब वेब पोर्टल पर होगा। लॉगिन के लिए कार्यालय से संपर्क करें।"
PORTAL_EN = "Operator work is handled in the web portal. Ask the office for login access."


# A whole message that is just a greeting (any case, surrounding spaces, trailing punctuation or
# emoji) starts the bot exactly like /start. "hi there" or "hello, I need a tractor" do not match.
GREETING_PATTERN = re.compile(
    r"^\s*(?:hi+|hello+|hey+|helo+|namaste|namaskar|ram\s+ram|नमस्ते|नमस्कार|हाय|हेलो|राम\s+राम)[\W_]*$",
    re.IGNORECASE,
)
GREETING_FILTER = filters.Regex(GREETING_PATTERN) & filters.ChatType.PRIVATE


def welcome_text(language_code: str | None) -> str:
    """Pick the welcome language for the given Telegram language_code."""
    return pick(language_code, WELCOME_HI, WELCOME_EN)


async def show_menu(context: ContextTypes.DEFAULT_TYPE, chat_id: int, language_code: str | None) -> None:
    """Show the farmer menu, replacing the tapped message when there is one."""
    await show(
        context,
        chat_id=chat_id,
        text=pick(language_code, MENU_PROMPT_HI, MENU_PROMPT_EN),
        reply_markup=farmer_menu(language_code),
    )


async def send_menu(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    role: str,
    language_code: str | None,
    remove_reply_keyboard: bool = False,
) -> None:
    """Greet a linked user and show their role menu."""
    context.user_data["lang"] = language_code
    if role == "operator":
        await show(context,
            chat_id=chat_id,
            text=pick(language_code, PORTAL_HI, PORTAL_EN),
            reply_markup=ReplyKeyboardRemove(),
        )
        return
    await show(context,
        chat_id=chat_id,
        text=welcome_text(language_code),
        reply_markup=ReplyKeyboardRemove() if remove_reply_keyboard else None,
    )
    menu = farmer_menu(language_code)
    await show(context,
        chat_id=chat_id,
        text=pick(language_code, MENU_PROMPT_HI, MENU_PROMPT_EN),
        reply_markup=menu,
    )


async def send_onboarding(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    language_code: str | None,
) -> None:
    """Ask an unlinked user to share their contact (with language buttons)."""
    await show(context,
        chat_id=chat_id,
        text=pick(language_code, CONTACT_REQUEST_HI, CONTACT_REQUEST_EN),
        reply_markup=share_contact_keyboard(language_code),
    )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data.pop("booking", None)
    chat_id = update.effective_chat.id
    user = update.effective_user
    telegram_language = user.language_code if user else None
    explicit_language = context.user_data.get("lang_explicit")

    account = await identity.get_linked_account(chat_id)
    if account is None:
        await send_onboarding(
            context, chat_id, explicit_language or telegram_language
        )
        return

    role, record = account
    # Explicit in-bot choice wins, then the farmer's stored preference,
    # then Telegram's language.
    language = (
        explicit_language
        or (record.preferred_language if role == "farmer" else None)
        or telegram_language
    )
    await send_menu(context, chat_id, role, language)


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    language = context.user_data.get("lang") or (user.language_code if user else None)
    account = await identity.get_linked_account(update.effective_chat.id)
    text = pick(language, PORTAL_HI, PORTAL_EN) if account and account[0] == "operator" else welcome_text(language)
    await show(context,
        chat_id=update.effective_chat.id,
        text=text,
    )


__all__ = ["start", "help_command", "send_menu", "send_onboarding", "show_menu", "welcome_text"]
