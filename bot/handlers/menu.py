"""Role-menu button callbacks."""

from telegram import Update
from telegram.ext import ContextTypes

from bot.handlers.farmer_records import show_my_bills, show_my_bookings
from bot.handlers.job_details import show_assigned_job_details
from bot.handlers.language import CHOOSE_EN, CHOOSE_HI
from bot.handlers.operator import show_todays_jobs
from bot.handlers.tools import show_overdue_tools
from bot.handlers.start import welcome_text
from bot.keyboards import language_keyboard
from bot.language import pick

COMING_SOON_HI = "यह सुविधा जल्द आ रही है।"
COMING_SOON_EN = "This feature is coming soon."


async def menu_action(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()

    if query.data == "menu:bookings":
        await show_my_bookings(update, context)
        return
    if query.data == "menu:bills":
        await show_my_bills(update, context)
        return
    if query.data == "menu:jobs":
        await show_todays_jobs(update, context)
        return
    if query.data == "menu:job_details":
        await show_assigned_job_details(update, context)
        return
    if query.data == "menu:overdue":
        await show_overdue_tools(update, context)
        return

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
