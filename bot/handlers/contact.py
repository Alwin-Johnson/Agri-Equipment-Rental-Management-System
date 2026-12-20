"""Contact-based account linking. Private chats only (enforced at registration)."""

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardRemove, Update
from telegram.ext import ContextTypes

from bot.handlers.start import send_menu
from bot.keyboards import share_contact_keyboard
from bot.language import pick
from bot.services.screen import show
from bot.services import identity
from core.models import Farmer
from core.phones import normalize_indian_phone

NOT_FOUND_HI = "फ़ोन नंबर {phone} से कोई खाता नहीं मिला। कृपया कार्यालय से यह नंबर जोड़ने को कहें।"
NOT_FOUND_EN = "No account found for phone number {phone}. Please ask the office to add this number."
REGISTER_ASK_HI = (
    "फ़ोन नंबर {phone} से कोई खाता नहीं मिला। क्या आप अभी नए किसान के रूप में पंजीकरण करना चाहते हैं? "
    "या कार्यालय से यह नंबर जोड़ने को कहें।"
)
REGISTER_ASK_EN = (
    "No account found for phone number {phone}. Would you like to register now as a new farmer? "
    "Or ask the office to add this number."
)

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

MECHANIC_LINKED_HI = "आप खेतसाथी मैकेनिक के रूप में जुड़ गए हैं। मशीन खराब होने की सूचना यहीं आएगी।"
MECHANIC_LINKED_EN = "You are linked as the KhetSaathi mechanic. Breakdown alerts will come here."

NOT_OWN_HI = "कृपया अपना खुद का फ़ोन नंबर साझा करने के लिए बटन पर टैप करें।"
NOT_OWN_EN = "Please tap the button to share your own phone number."


async def handle_contact(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    contact = update.effective_message.contact
    user = update.effective_user
    chat_id = update.effective_chat.id
    language = user.language_code if user else None

    # Only the sender's own contact may be linked (blocks forwarded contact cards).
    if user is None or contact.user_id is None or contact.user_id != user.id:
        await show(context,
            chat_id=chat_id, text=pick(language, NOT_OWN_HI, NOT_OWN_EN),
            reply_markup=share_contact_keyboard(language),
        )
        return

    outcome, record = await identity.link_by_phone(chat_id, contact.phone_number)
    # Mechanics link alongside, not instead: the same number can also belong to a farmer or operator.
    mechanic_outcome, _mechanic = await identity.link_mechanic_by_phone(chat_id, contact.phone_number)
    mechanic_linked = mechanic_outcome in (identity.LINKED, identity.ALREADY_LINKED)
    if mechanic_linked:
        await context.bot.send_message(
            chat_id=chat_id,
            text=pick(language, MECHANIC_LINKED_HI, MECHANIC_LINKED_EN),
            reply_markup=ReplyKeyboardRemove(),
        )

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
        await send_menu(context, chat_id, role, stored_language, remove_reply_keyboard=True)
        return

    if mechanic_linked:
        return
    if outcome == identity.NOT_FOUND and mechanic_outcome == identity.IN_USE:
        # The number is a mechanic's but that mechanic record belongs to another chat.
        outcome = identity.IN_USE
    if outcome == identity.NOT_FOUND:
        phone = identity.normalize_phone(contact.phone_number)
        masked_phone = "******" + (phone[-4:] if len(phone) > 4 else "")
        if normalize_indian_phone(contact.phone_number):
            # The number came from the sender's own contact card, so it is safe to register it.
            context.user_data["register_phone"] = contact.phone_number
            await show(context,
                chat_id=chat_id,
                text=pick(language, REGISTER_ASK_HI, REGISTER_ASK_EN).format(phone=masked_phone),
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton(pick(language, "✅ हाँ, पंजीकरण करें", "✅ Yes, register"), callback_data="reg:yes"),
                    InlineKeyboardButton(pick(language, "नहीं", "No"), callback_data="reg:no"),
                ]]),
            )
            return
        text = pick(language, NOT_FOUND_HI, NOT_FOUND_EN).format(phone=masked_phone)
    elif outcome == identity.AMBIGUOUS:
        text = pick(language, AMBIGUOUS_HI, AMBIGUOUS_EN)
    else:  # IN_USE
        text = pick(language, IN_USE_HI, IN_USE_EN)

    await show(context,
        chat_id=chat_id,
        text=text,
        reply_markup=share_contact_keyboard(language),
    )
