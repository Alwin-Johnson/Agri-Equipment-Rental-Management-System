"""Role-menu button callbacks."""

from telegram import Update
from telegram.ext import ContextTypes

from bot.handlers.farmer_records import show_my_bills, show_my_bookings
from bot.handlers.tracking import show_tracking
from bot.handlers.language import CHOOSE_EN, CHOOSE_HI
from bot.handlers.start import PORTAL_EN, PORTAL_HI, show_menu, welcome_text
from bot.keyboards import back_only_keyboard, language_keyboard, with_back
from bot.language import pick
from bot.services import identity
from bot.services.screen import show

COMING_SOON_HI = "यह सुविधा जल्द आ रही है।"
COMING_SOON_EN = "This feature is coming soon."

async def operator_portal_action(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.callback_query.answer()
    language = context.user_data.get("lang") or getattr(update.effective_user, "language_code", None)
    await show(context,
        chat_id=update.effective_chat.id,
        text=pick(language, PORTAL_HI, PORTAL_EN),
    )


async def menu_action(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()

    if (account := await identity.get_linked_account(update.effective_chat.id)) and account[0] == "operator":
        language = context.user_data.get("lang") or getattr(update.effective_user, "language_code", None)
        await show(context,
            chat_id=update.effective_chat.id, text=pick(language, PORTAL_HI, PORTAL_EN),
        )
        return

    if query.data == "menu:home":
        await show_menu(context, update.effective_chat.id, context.user_data.get("lang") or getattr(update.effective_user, "language_code", None))
        return
    if query.data == "menu:bookings":
        await show_my_bookings(update, context)
        return
    if query.data == "menu:bills":
        await show_my_bills(update, context)
        return
    if query.data == "menu:tracking":
        await show_tracking(update, context)
        return
    user = update.effective_user
    language = context.user_data.get("lang") or (user.language_code if user else None)
    chat_id = update.effective_chat.id

    if query.data == "menu:language":
        await show(context,
            chat_id=chat_id,
            text=pick(language, CHOOSE_HI, CHOOSE_EN),
            reply_markup=with_back(language_keyboard(), language),
        )
        return

    if query.data == "menu:help":
        text = welcome_text(language)
    else:
        text = pick(language, COMING_SOON_HI, COMING_SOON_EN)

    await show(context, chat_id=chat_id, text=text, reply_markup=back_only_keyboard(language))
