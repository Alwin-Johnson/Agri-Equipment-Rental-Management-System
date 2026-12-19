from urllib.parse import urlencode

from django.utils import timezone

from core.formatting import format_decimal
from core.phones import normalize_indian_phone as normalize_phone


def whatsapp_url(phone, text):
    number = normalize_phone(phone)
    return f"https://wa.me/91{number}?{urlencode({'text': text})}" if number else ""


def farmer_greeting(farmer):
    return f"नमस्ते {farmer.name} जी, धरती एग्री रेंटल्स से।"


def booking_message(booking, assignment=None, position=None):
    greeting = f"नमस्ते {booking.farmer.name} जी, "
    signature = " – धरती एग्री रेंटल्स"
    if assignment and assignment.slot.lower and assignment.slot.upper:
        start = timezone.localtime(assignment.slot.lower)
        end = timezone.localtime(assignment.slot.upper)
        return (
            greeting + f"आपकी बुकिंग पक्की है: {booking.machine_type}, {start:%d/%m/%Y} को "
            f"{start:%H:%M}–{end:%H:%M} बजे, गाँव {booking.village}। "
            f"ऑपरेटर: {assignment.operator} ({assignment.operator.phone})।" + signature
        )
    if position is not None:
        return (
            greeting + f"आपकी {booking.machine_type} बुकिंग मिल गई है। कतार में आपका नंबर {position} है। "
            "मशीन तय होते ही हम बताएँगे।" + signature
        )
    return farmer_greeting(booking.farmer)


def bill_reminder(bill, balance, vpa):
    text = f"नमस्ते {bill.farmer.name} जी, बिल {bill.number} के ₹{balance:.2f} बाकी हैं (देय तिथि {bill.due_date:%d/%m/%Y})।"
    if vpa:
        text += f" UPI से भुगतान करें: {vpa}।"
    return text + " धन्यवाद – धरती एग्री रेंटल्स"


def dispute_resolved(bill, total, balance):
    if bill.farmer.preferred_language == "en":
        return (
            f"Hello {bill.farmer.name}, we have looked into your complaint about bill {bill.number}. "
            f"The bill is now ₹{total:.2f}, with ₹{balance:.2f} left to pay. – Dharti Agri Rentals"
        )
    return (
        f"नमस्ते {bill.farmer.name} जी, बिल {bill.number} पर आपकी शिकायत देख ली गई है। "
        f"अब बिल ₹{total:.2f} का है, ₹{balance:.2f} बाकी हैं। – धरती एग्री रेंटल्स"
    )


def payment_received(bill, amount, balance):
    english = bill.farmer.preferred_language == "en"
    if english:
        text = f"Hello {bill.farmer.name}, we received your payment of ₹{amount:.2f} for bill {bill.number}."
        text += " The bill is fully paid. Thank you!" if balance <= 0 else f" ₹{balance:.2f} is still to pay."
        return text + " – Dharti Agri Rentals"
    text = f"नमस्ते {bill.farmer.name} जी, बिल {bill.number} के लिए ₹{amount:.2f} का भुगतान मिल गया है।"
    text += " पूरा बिल चुका दिया गया, धन्यवाद!" if balance <= 0 else f" ₹{balance:.2f} अभी बाकी हैं।"
    return text + " – धरती एग्री रेंटल्स"


def booking_changed(booking, assignment):
    start = timezone.localtime(assignment.slot.lower)
    end = timezone.localtime(assignment.slot.upper)
    return (
        f"नमस्ते {booking.farmer.name} जी, आपकी बुकिंग का समय बदला है: {booking.machine_type}, "
        f"{start:%d/%m/%Y} को {start:%H:%M}–{end:%H:%M} बजे। – धरती एग्री रेंटल्स"
    )


def booking_cancelled(booking):
    return (
        f"नमस्ते {booking.farmer.name} जी, आपकी {booking.machine_type} की बुकिंग रद्द कर दी गई है।"
        " – धरती एग्री रेंटल्स"
    )


def job_tomorrow(assignment):
    booking = assignment.booking
    start = timezone.localtime(assignment.slot.lower)
    return (
        f"नमस्ते {booking.farmer.name} जी, कल {start:%H:%M} बजे {assignment.machine} आपके खेत "
        f"({booking.village}) पहुँचेगा। ऑपरेटर: {assignment.operator}। – धरती एग्री रेंटल्स"
    )


def tool_overdue(checkout, today):
    from operations.tool_services import return_preview

    days = (today - checkout.due_back).days
    due = checkout.due_back.strftime("%d/%m/%Y")
    name = checkout.tool.name
    late_amount = return_preview(checkout)["late_amount"]
    if checkout.farmer.preferred_language == "hi":
        return f"नमस्ते {checkout.farmer.name}, {name} (उपकरण #{checkout.tool_id}) की वापसी {due} को थी। यह {days} दिन से लेट है। अनुमानित विलंब शुल्क ₹{late_amount:.2f} है। कृपया इसे वापस करें।"
    return f"Hello {checkout.farmer.name}, {name} (tool #{checkout.tool_id}) was due on {due} and is {days} days overdue. Estimated late charge: ₹{late_amount:.2f}. Please return it."


def follow_up_label(language, name, acres, stubble=False):
    """Button text for the follow-up offer, e.g. straw reaper after a combine harvest."""
    acres = format_decimal(acres)
    if language == "hi":
        head = f"पराली न जलाएं — {name} बुक करें" if stubble else f"{name} बुक करें"
        return f"{head} ({acres} एकड़)"
    head = f"Don't burn the stubble: book {name}" if stubble else f"Book {name}"
    return f"{head} ({acres} acres)"


def job_confirmation_markup(job_id, language, follow_up=None):
    """Confirm and dispute buttons. ``follow_up`` is ``(machine type name, acres, stubble)`` for an extra 1-tap offer."""
    confirm, dispute = ("पुष्टि करें", "विवाद करें") if language == "hi" else ("Confirm", "Dispute")
    rows = [[
        {"text": confirm, "callback_data": f"job:ok:{job_id}"},
        {"text": dispute, "callback_data": f"job:bad:{job_id}"},
    ]]
    if follow_up:
        rows.append([{"text": follow_up_label(language, *follow_up), "callback_data": f"job:follow:{job_id}"}])
    return {"inline_keyboard": rows}


def job_completed(job, bill, vpa=""):
    booking = job.assignment.booking
    hours = format_decimal(job.hours_worked) if job.hours_worked is not None else "0"
    acres = format_decimal(job.acres_covered) if job.acres_covered is not None else "0"
    if booking.farmer.preferred_language == "en":
        text = (
            f"Hello {booking.farmer.name}, your {booking.machine_type} job is complete. "
            f"Hours: {hours}, area: {acres} acres, bill {bill.number}: ₹{bill.total:.2f}."
        )
        if vpa:
            text += f" Pay using UPI: {vpa}."
        return text + " Please confirm. – Dharti Agri Rentals"
    text = (
        f"नमस्ते {booking.farmer.name} जी, आपका {booking.machine_type} का काम पूरा हो गया है। "
        f"घंटे: {hours}, क्षेत्रफल: {acres} एकड़, बिल {bill.number}: ₹{bill.total:.2f}।"
    )
    if vpa:
        text += f" UPI से भुगतान करें: {vpa}।"
    return text + " कृपया पुष्टि करें। – धरती एग्री रेंटल्स"
