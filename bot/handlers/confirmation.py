"""Farmer confirmation or dispute of a completed field job."""

from asgiref.sync import sync_to_async
from django.db import transaction
from django.utils import timezone
from telegram import Update
from telegram.ext import ContextTypes

from bot.handlers.access import require_linked_farmer
from bot.language import pick
from bot.services.screen import show
from operations.models import Job


def _record_job_confirmation_sync(farmer_id: int, job_id: int, action: str) -> str:
    with transaction.atomic():
        job = (
            Job.objects.select_for_update()
            .select_related("assignment__booking")
            .filter(pk=job_id)
            .first()
        )
        if job is None or job.assignment.booking.farmer_id != farmer_id:
            return "not_owner"
        if job.farmer_confirmation != Job.FarmerConfirmation.PENDING:
            return "already_set"
        job.farmer_confirmation = (
            Job.FarmerConfirmation.CONFIRMED
            if action == "ok"
            else Job.FarmerConfirmation.DISPUTED
        )
        job.confirmed_at = timezone.now()
        job.save(update_fields=["farmer_confirmation", "confirmed_at"])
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
    elif outcome == "already_set":
        text = pick(
            lang,
            "इस काम पर आपकी प्रतिक्रिया पहले ही दर्ज हो चुकी है।",
            "Your response for this job has already been recorded.",
        )
    elif outcome == "ok":
        text = pick(
            lang,
            "पुष्टि करने के लिए धन्यवाद! 🙏",
            "Thank you for confirming!",
        )
    else:
        text = pick(lang, "ऑफिस आपसे संपर्क करेगा", "The office will contact you")

    await show(context, chat_id=update.effective_chat.id, text=text)
