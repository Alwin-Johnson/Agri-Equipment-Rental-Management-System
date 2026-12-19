"""Contact-based account linking. Private chats only (enforced at registration)."""

from telegram import Update
from telegram.ext import ContextTypes

from bot.handlers.start import send_menu
from bot.keyboards import share_contact_keyboard
from bot.language import pick
from bot.services import identity
from core.models import Farmer

NOT_FOUND_HI = "इस फ़ोन नंबर से कोई खाता नहीं मिला। कृपया किराया स्टाफ़ से संपर्क करें।"
NOT_FOUND_EN = "No account found for this phone number. Please contact our rental staff."

AMBIGUOUS_HI = (
    "यह फ़ोन नंबर एक से अधिक खातों से मेल खाता है। "
    "कृपया किराया स्टाफ़ से संपर्क करें।"
)
AMBIGUOUS_EN = (
    "This phone number matches more than one account. "
    "Please contact our rental staff."
)

IN_USE_HI = (
    "यह खाता पहले से किसी और टेलीग्राम खाते से जुड़ा है। "
    "कृपया किराया स्टाफ़ से संपर्क करें।"
)
IN_USE_EN = (
    "This account is already linked to another Telegram account. "
    "Please contact our rental staff."
)

NOT_OWN_HI = "कृपया अपना खुद का फ़ोन नंबर साझा करने के लिए बटन पर टैप करें।"
NOT_OWN_EN = "Please tap the button to share your own phone number."


async def handle_contact(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    contact = update.effective_message.contact
    user = update.effective_user
    chat_id = update.effective_chat.id
    language = user.language_code if user else None

    # Only the sender's own contact may be linked (blocks forwarded contact cards).
    if contact.user_id != user.id:
        await context.bot.send_message(
            chat_id=chat_id, text=pick(language, NOT_OWN_HI, NOT_OWN_EN),
        )
        return

    phone = identity.normalize_phone(contact.phone_number)
    outcome, record = await identity.link_by_phone(chat_id, phone)

    if outcome in (identity.LINKED, identity.ALREADY_LINKED):
        role = "farmer" if isinstance(record, Farmer) else "operator"
        explicit_language = context.user_data.get("lang_explicit")
        stored_language = (
            explicit_language
            or (record.preferred_language if role == "farmer" else None)
            or language
        )
        if role == "farmer" and explicit_language:
            # An explicitly chosen language wins over the stored preference.
            await identity.set_farmer_language(record.pk, explicit_language)
        await send_menu(
            context, chat_id, role, stored_language, remove_reply_keyboard=True
        )
        return

    if outcome == identity.NOT_FOUND:
        text = pick(language, NOT_FOUND_HI, NOT_FOUND_EN)
    elif outcome == identity.AMBIGUOUS:
        text = pick(language, AMBIGUOUS_HI, AMBIGUOUS_EN)
    else:  # IN_USE
        text = pick(language, IN_USE_HI, IN_USE_EN)

    await context.bot.send_message(
        chat_id=chat_id,
        text=text,
        reply_markup=share_contact_keyboard(language),
    )
