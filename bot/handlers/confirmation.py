"""Farmer confirmation or dispute of a completed field job."""

from asgiref.sync import sync_to_async
from django.core.exceptions import ValidationError
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from bookings.follow_up import book_follow_up, get_offer
from bot.handlers.access import require_linked_farmer
from bot.keyboards import back_button
from bot.language import pick
from bot.services.screen import TAPPED, show
from core.formatting import format_decimal
from core.models import MachineType
from dashboard.templatetags.ks import inr
from operations.models import Job
from operations.services import FarmerAlreadyAnswered, record_farmer_confirmation


def _record_job_confirmation_sync(farmer_id: int, job_id: int, action: str) -> str:
    job = Job.objects.select_related("assignment__booking").filter(pk=job_id).first()
    if job is None or job.assignment.booking.farmer_id != farmer_id:
        return "not_owner"
    decision = Job.FarmerConfirmation.CONFIRMED if action == "ok" else Job.FarmerConfirmation.DISPUTED
    try:
        record_farmer_confirmation(job, decision, via=Job.ConfirmedVia.TELEGRAM)
    except FarmerAlreadyAnswered as exc:
        # Answered once already (by Telegram or on the operator's phone): keep that answer.
        return f"already_{exc.decision.lower()}"
    except ValidationError:
        return "not_completed"
    return action


async def job_confirmation_action(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle farmer job:ok:<id> and job:bad:<id> callbacks."""
    query = update.callback_query
    await query.answer()

    farmer = await require_linked_farmer(update, context)
    if farmer is None:
        return
    lang = context.user_data.get("lang") or farmer.preferred_language or "hi"

    _, action, raw_id = query.data.split(":")
    outcome = await sync_to_async(_record_job_confirmation_sync, thread_sensitive=True)(
        farmer.pk, int(raw_id), action
    )
    if outcome == "not_owner":
        text = pick(
            lang,
            "आप केवल अपने काम की पुष्टि कर सकते हैं।",
            "You can only confirm your own job.",
        )
    elif outcome == "already_confirmed":
        text = pick(lang, "इस काम की पुष्टि पहले ही हो चुकी है।", "This job is already confirmed. Nothing changed.")
    elif outcome == "already_disputed":
        text = pick(lang, "इस काम पर आपत्ति पहले ही दर्ज हो चुकी है।", "This job is already disputed. Nothing changed.")
    elif outcome == "ok":
        text = pick(
            lang,
            "पुष्टि करने के लिए धन्यवाद! 🙏",
            "Thank you for confirming!",
        )
    else:
        text = pick(lang, "ऑफिस आपसे संपर्क करेगा", "The office will contact you")

    await show(context, chat_id=update.effective_chat.id, text=text)


def _follow_up_screen(offer, lang):
    """Confirm screen text for a follow-up booking: farmer's village, acres, machine type, window and estimate."""
    machine_type = offer.machine_type
    acres = format_decimal(offer.acres)
    dates = f"{offer.preferred_from:%d/%m/%Y} – {offer.preferred_to:%d/%m/%Y}"
    estimate = offer.estimate
    line_hi = line_en = ""
    if estimate and estimate["total"] is not None:
        unit_hi = "एकड़" if estimate["unit"] == MachineType.BillingUnit.ACRE else "दिन"
        unit_en = "acre" if estimate["unit"] == MachineType.BillingUnit.ACRE else "day"
        line_hi = f"\nअनुमानित राशि: {inr(estimate['total'])} ({inr(estimate['rate'])}/{unit_hi})"
        line_en = f"\nEstimated price: {inr(estimate['total'])} ({inr(estimate['rate'])}/{unit_en})"
    elif estimate:
        line_hi = f"\nदर: {inr(estimate['rate'])}/घंटा (मीटर के अनुसार)"
        line_en = f"\nRate: {inr(estimate['rate'])}/hour (billed from hour meter)"
    head_hi = "पराली न जलाएं! " if offer.is_stubble else ""
    head_en = "Don't burn the stubble! " if offer.is_stubble else ""
    village = offer.booking.village.name
    return pick(
        lang,
        f"{head_hi}कृपया बुकिंग जांचें:\nमशीन: {machine_type.name}\nगाँव: {village}\nक्षेत्रफल: {acres} एकड़\n"
        f"तारीख: {dates}{line_hi}",
        f"{head_en}Please confirm your booking:\nEquipment: {machine_type.name}\nVillage: {village}\n"
        f"Area: {acres} acres\nDates: {dates}{line_en}",
    )


async def job_follow_up_action(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle job:follow:<id> (show the confirm screen) and job:follow_yes:<id> (book it, once)."""
    query = update.callback_query
    await query.answer()

    farmer = await require_linked_farmer(update, context)
    if farmer is None:
        return
    lang = context.user_data.get("lang") or farmer.preferred_language or "hi"
    chat_id = update.effective_chat.id

    _, action, raw_id = query.data.split(":")
    job_id = int(raw_id)
    not_yours = pick(lang, "आप केवल अपने काम की बुकिंग कर सकते हैं।", "You can only book for your own job.")
    already = pick(
        lang, "इस काम के लिए बुकिंग पहले ही हो चुकी है।", "This offer has already been booked.",
    )
    unavailable = pick(lang, "यह ऑफर अब उपलब्ध नहीं है।", "This offer is no longer available.")

    if action == "follow":
        # Always answer in a new message, so the job's own Confirm and Dispute buttons stay usable.
        if isinstance(context.chat_data, dict):
            context.chat_data.pop(TAPPED, None)
        outcome, offer = await sync_to_async(get_offer, thread_sensitive=True)(job_id, farmer.pk)
        if outcome == "ok":
            keyboard = InlineKeyboardMarkup([[
                InlineKeyboardButton(pick(lang, "हाँ, बुक करें", "Yes, book"), callback_data=f"job:follow_yes:{job_id}"),
                back_button(lang, "menu:home"),
            ]])
            await show(context, chat_id=chat_id, text=_follow_up_screen(offer, lang), reply_markup=keyboard)
            return
        text = {"not_owner": not_yours, "already": already}.get(outcome, unavailable)
        await show(context, chat_id=chat_id, text=text)
        return

    outcome, booking = await sync_to_async(book_follow_up, thread_sensitive=True)(job_id, farmer.pk)
    if outcome == "created":
        text = pick(
            lang,
            f"बुकिंग मिल गई! नंबर #{booking.pk}। ऑफिस मशीन तय करके आपको संदेश भेजेगा।",
            f"Booking received! Number #{booking.pk}. The office will assign a machine and send you a message.",
        )
    elif outcome == "already":
        text = already + (pick(lang, f" नंबर #{booking.pk}।", f" Number #{booking.pk}.") if booking else "")
    elif outcome == "not_owner":
        text = not_yours
    elif outcome == "invalid":
        text = pick(lang, "बुकिंग नहीं बन सकी। कृपया ऑफिस से संपर्क करें।", "Could not create the booking. Please contact the office.")
    else:
        text = unavailable
    await show(context, chat_id=chat_id, text=text)
