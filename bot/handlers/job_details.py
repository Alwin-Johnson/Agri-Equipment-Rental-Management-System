"""Read-only detail view of the assignments given to a linked operator."""

from asgiref.sync import sync_to_async
from telegram import Update
from telegram.ext import ContextTypes

from bot.handlers.access import operator_language, require_linked_operator
from bot.handlers.operator import format_slot_range, today_assignments, today_ist_bounds
from bot.language import pick
from core.formatting import format_decimal


def _job_details_sync(operator_id: int) -> list[dict]:
    tz, _, _ = today_ist_bounds()
    assignments = today_assignments(operator_id).select_related("machine__machine_type")
    rows = []
    for assignment in assignments:
        job = getattr(assignment, "job", None)
        machine = assignment.machine
        booking = assignment.booking
        start_meter = format_decimal(job.start_hour_meter) if job and job.start_hour_meter is not None else "—"
        end_meter = format_decimal(job.end_hour_meter) if job and job.end_hour_meter is not None else "—"
        acres = (
            format_decimal(job.acres_covered)
            if job and job.acres_covered is not None
            else format_decimal(booking.area_acres)
        )
        service_hours = machine.service_due_in_hours
        rows.append({
            "slot": format_slot_range(assignment.slot, tz),
            "machine": machine.name,
            "farmer": booking.farmer.name,
            "phone": booking.farmer.phone,
            "village": booking.village.name,
            "start_meter": start_meter,
            "end_meter": end_meter,
            "acres": acres,
            "lat": job.lat if job else None,
            "lng": job.lng if job else None,
            "service_overdue": machine.is_service_overdue,
            "service_due": format_decimal(service_hours),
        })
    return rows


async def show_assigned_job_details(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """List today's assigned jobs with meter, acres, location and service status."""
    operator = await require_linked_operator(update, context)
    if operator is None:
        return
    lang = operator_language(context)
    rows = await sync_to_async(_job_details_sync, thread_sensitive=True)(operator.pk)
    if not rows:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=pick(lang, "आज कोई सौंपा गया काम नहीं है।", "No jobs assigned for today."),
        )
        return

    lines = [pick(lang, "सौंपे गए कामों का विवरण:", "Assigned job details:")]
    for row in rows:
        if row["service_overdue"]:
            service_hi, service_en = "सर्विस ओवरड्यू", "Service overdue"
        else:
            service_hi = f"सर्विस बाकी {row['service_due']} घंटे"
            service_en = f"Service due in {row['service_due']} hrs"
        lines.append(f"• {row['slot']} | {row['machine']} | {row['village']}")
        lines.append(pick(
            lang,
            f"  किसान: {row['farmer']} ({row['phone']}) | क्षेत्र: {row['acres']} एकड़\n"
            f"  मीटर: {row['start_meter']} → {row['end_meter']} | {service_hi}",
            f"  Farmer: {row['farmer']} ({row['phone']}) | Area: {row['acres']} acres\n"
            f"  Meter: {row['start_meter']} → {row['end_meter']} | {service_en}",
        ))
        if row["lat"] is not None and row["lng"] is not None:
            url = f"https://www.google.com/maps?q={row['lat']},{row['lng']}"
            lines.append(pick(lang, f"  लोकेशन: {url}", f"  Location: {url}"))
    await context.bot.send_message(chat_id=update.effective_chat.id, text="\n".join(lines))
