"""Farmer-visible status for the farmer's own machine assignments."""

from asgiref.sync import sync_to_async
from django.utils import timezone
from telegram import Update
from telegram.ext import ContextTypes

from bookings.models import Assignment, Booking
from bot.handlers.access import farmer_language, require_linked_farmer
from bot.language import pick
from core.models import Machine
from operations.models import Job


def _tracking_lines(farmer_id, language):
    bookings = list(
        Booking.objects.filter(farmer_id=farmer_id)
        .exclude(status__in=(Booking.Status.COMPLETED, Booking.Status.CANCELLED))
        .select_related("machine_type")
        .order_by("-created_at", "-pk")[:5]
    )
    if not bookings:
        return []
    assignments = {
        row.booking_id: row for row in
        Assignment.objects.filter(
            booking_id__in=[booking.pk for booking in bookings], is_active=True,
        ).select_related("machine", "operator")
    }
    jobs = {
        row.assignment_id: row for row in Job.objects.filter(
            assignment_id__in=[row.pk for row in assignments.values()]
        )
    }
    lines = []
    for booking in bookings:
        lines.append(f"#{booking.pk} · {booking.machine_type.name} · {booking.get_status_display()}")
        assignment = assignments.get(booking.pk)
        if assignment is None:
            lines.append(pick(language, "मशीन अभी तय नहीं हुई है; बुकिंग कतार में है।", "No machine assigned yet; the booking is waiting in the queue."))
            continue
        scheduled = timezone.localtime(assignment.slot.lower).strftime("%d/%m/%Y %H:%M")
        lines.append(pick(language,
            f"मशीन: {assignment.machine.name}; ऑपरेटर: {assignment.operator.name}; समय: {scheduled}",
            f"Machine: {assignment.machine.name}; operator: {assignment.operator.name}; scheduled: {scheduled}"))
        if assignment.machine.status == Machine.Status.BROKEN:
            lines.append(pick(language, "मशीन खराब है; नया समय दफ्तर बताएगा।", "Machine broken; the office will confirm a new arrangement."))
        job = jobs.get(assignment.pk)
        if job and job.lat is not None and job.lng is not None:
            lines.append(pick(language,
                f"इस काम का दर्ज स्थान: {job.lat}, {job.lng} (दर्ज करने का समय उपलब्ध नहीं)",
                f"Recorded location for this job: {job.lat}, {job.lng} (recording time unavailable)"))
    return lines


async def show_tracking(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    farmer = await require_linked_farmer(update, context)
    if farmer is None:
        return
    language = farmer_language(context)
    lines = await sync_to_async(_tracking_lines, thread_sensitive=True)(farmer.pk, language)
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text="\n".join(lines) if lines else pick(language, "अभी कोई चालू बुकिंग नहीं है।", "You have no open bookings."),
    )
