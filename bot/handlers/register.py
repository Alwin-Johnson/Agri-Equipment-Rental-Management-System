"""Self-registration: a farmer whose shared phone number has no account can create one.

handle_contact stores the verified number in user_data["register_phone"] and asks first;
this conversation asks for the name, district and village, then creates and links the farmer.
"""

from datetime import timedelta

from asgiref.sync import sync_to_async
from django.conf import settings
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes, ConversationHandler, MessageHandler, filters

from bot.handlers.contact import AMBIGUOUS_EN, AMBIGUOUS_HI, IN_USE_EN, IN_USE_HI
from bot.handlers.start import GREETING_FILTER, send_menu, start
from bot.keyboards import cancel_button, share_contact_keyboard
from bot.language import is_hindi, pick
from bot.services import identity
from bot.services.screen import show
from core.models import District, Farmer, Village

NAME, VILLAGE = range(2)


def _lang(update: Update, context: ContextTypes.DEFAULT_TYPE) -> str | None:
    user = update.effective_user
    return context.user_data.get("lang_explicit") or (user.language_code if user else None)


def _cancel_row(lang):
    return [cancel_button(lang, "reg:cancel")]


def _districts() -> list[District]:
    return list(District.objects.filter(village__isnull=False).distinct().order_by("name", "pk"))


def _villages(district_id: int) -> list[Village]:
    return list(Village.objects.filter(district_id=district_id).order_by("name", "pk"))


def _village(village_id: int) -> Village | None:
    return Village.objects.filter(pk=village_id).first()


async def ask_name(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    lang = _lang(update, context)
    if not context.user_data.get("register_phone"):
        await show(context,
            chat_id=update.effective_chat.id,
            text=pick(lang, "कृपया पहले अपना फ़ोन नंबर साझा करें।", "Please share your phone number first."),
            reply_markup=share_contact_keyboard(lang),
        )
        return ConversationHandler.END
    await show(context,
        chat_id=update.effective_chat.id,
        text=pick(lang, "आपका नाम क्या है? (जैसे: रमेश पटेल)", "What is your name? (for example: Ramesh Patel)"),
        reply_markup=InlineKeyboardMarkup([_cancel_row(lang)]),
    )
    return NAME


async def receive_name(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    lang = _lang(update, context)
    name = " ".join(update.effective_message.text.split())
    if not 2 <= len(name) <= 100 or not any(ch.isalpha() for ch in name):
        await show(context,
            chat_id=update.effective_chat.id,
            text=pick(lang, "कृपया अपना पूरा नाम लिखें (2 से 100 अक्षर)।", "Please type your full name (2 to 100 letters)."),
            reply_markup=InlineKeyboardMarkup([_cancel_row(lang)]),
        )
        return NAME
    context.user_data["register_name"] = name
    return await _ask_district(update, context)


async def _ask_district(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    lang = _lang(update, context)
    districts = await sync_to_async(_districts, thread_sensitive=True)()
    if len(districts) == 1:
        return await _ask_village(update, context, districts[0].pk, only_district=True)
    rows = [[InlineKeyboardButton(d.name, callback_data=f"reg:dist:{d.pk}")] for d in districts]
    await show(context,
        chat_id=update.effective_chat.id,
        text=pick(lang, "आपका खेत किस ज़िले में है?", "Which district is your farm in?"),
        reply_markup=InlineKeyboardMarkup([*rows, _cancel_row(lang)]),
    )
    return VILLAGE


async def _ask_village(update, context, district_id: int, only_district: bool = False) -> int:
    lang = _lang(update, context)
    villages = await sync_to_async(_villages, thread_sensitive=True)(district_id)
    buttons = [InlineKeyboardButton(v.name, callback_data=f"reg:vil:{v.pk}") for v in villages]
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    if not only_district:
        rows.append([InlineKeyboardButton(pick(lang, "ज़िला बदलें", "Change district"), callback_data="reg:districts")])
    await show(context,
        chat_id=update.effective_chat.id,
        text=pick(lang, "आपका गाँव कौन-सा है?", "Which village are you from?"),
        reply_markup=InlineKeyboardMarkup([*rows, _cancel_row(lang)]),
    )
    return VILLAGE


async def choose_district(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.callback_query.answer()
    return await _ask_village(update, context, int(update.callback_query.data.rsplit(":", 1)[1]))


async def show_districts(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.callback_query.answer()
    return await _ask_district(update, context)


async def choose_village(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.callback_query.answer()
    lang = _lang(update, context)
    chat_id = update.effective_chat.id
    phone, name = context.user_data.get("register_phone"), context.user_data.get("register_name")
    village = await sync_to_async(_village, thread_sensitive=True)(int(update.callback_query.data.rsplit(":", 1)[1]))
    if not phone or not name or village is None:
        return await _ask_district(update, context) if phone and name else ConversationHandler.END

    language = Farmer.Language.HINDI if is_hindi(lang) else Farmer.Language.ENGLISH
    outcome, record = await identity.register_farmer(chat_id, phone, name, village.pk, language)
    context.user_data.pop("register_phone", None)
    context.user_data.pop("register_name", None)
    if outcome in (identity.LINKED, identity.ALREADY_LINKED):
        role = "farmer" if isinstance(record, Farmer) else "operator"
        await show(context,
            chat_id=chat_id,
            text=pick(lang, f"पंजीकरण हो गया, {record.name}! अब आप मशीन बुक कर सकते हैं।",
                      f"You're registered, {record.name}! You can book machines now."),
        )
        await send_menu(context, chat_id, role, lang, remove_reply_keyboard=True)
        return ConversationHandler.END
    await show(context,
        chat_id=chat_id,
        text=pick(lang, AMBIGUOUS_HI, AMBIGUOUS_EN) if outcome == identity.AMBIGUOUS else pick(lang, IN_USE_HI, IN_USE_EN),
        reply_markup=share_contact_keyboard(lang),
    )
    return ConversationHandler.END


async def decline(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """No, or Cancel during registration: point to the office and keep the share-number button."""
    if update.callback_query:
        await update.callback_query.answer()
    lang = _lang(update, context)
    context.user_data.pop("register_phone", None)
    context.user_data.pop("register_name", None)
    await show(context,
        chat_id=update.effective_chat.id,
        text=pick(lang, "ठीक है। कार्यालय से यह नंबर जोड़ने को कहें, फिर अपना नंबर फिर से साझा करें।",
                  "OK. Ask the office to add this number, then share your number again."),
        reply_markup=share_contact_keyboard(lang),
    )
    return ConversationHandler.END


async def restart(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.pop("register_name", None)
    await start(update, context)
    return ConversationHandler.END


def register_conversation_handler() -> ConversationHandler:
    private_text = filters.TEXT & ~filters.COMMAND & ~GREETING_FILTER & filters.ChatType.PRIVATE
    return ConversationHandler(
        entry_points=[
            CallbackQueryHandler(ask_name, pattern=r"^reg:yes$"),
            CallbackQueryHandler(decline, pattern=r"^reg:no$"),
        ],
        states={
            NAME: [MessageHandler(private_text, receive_name)],
            VILLAGE: [
                CallbackQueryHandler(choose_district, pattern=r"^reg:dist:\d+$"),
                CallbackQueryHandler(show_districts, pattern=r"^reg:districts$"),
                CallbackQueryHandler(choose_village, pattern=r"^reg:vil:\d+$"),
            ],
        },
        fallbacks=[
            CallbackQueryHandler(decline, pattern=r"^reg:(?:cancel|no)$"),
            CommandHandler(["start", "help"], restart, filters=filters.ChatType.PRIVATE),
            MessageHandler(GREETING_FILTER, restart),
        ],
        allow_reentry=True,
        conversation_timeout=timedelta(minutes=settings.BOT_CONVERSATION_TIMEOUT_MINUTES),
    )
