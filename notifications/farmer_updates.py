"""Farmer texts for changes that staff make, one builder per event.

Texts are Hindi unless the farmer chose English. Each one names the booking as ``KS-<id>`` (or the bill
number) and ends with the business signature. Phone numbers are plain ``+91`` text so they can be tapped.
"""

from django.utils import timezone

from core.formatting import format_decimal
from core.phones import normalize_indian_phone

SIGNATURE_HI = "– धरती एग्री रेंटल्स"
SIGNATURE_EN = "– Dharti Agri Rentals"


def is_english(farmer) -> bool:
    return farmer.preferred_language == "en"


def sign(farmer) -> str:
    return SIGNATURE_EN if is_english(farmer) else SIGNATURE_HI


def tel(phone) -> str:
    """The number as ``+91XXXXXXXXXX`` when it is a valid Indian mobile, otherwise as stored."""
    number = normalize_indian_phone(phone)
    return f"+91{number}" if number else (phone or "")


def booking_ref(booking) -> str:
    return f"KS-{booking.pk}"


def _slot_parts(assignment):
    start = timezone.localtime(assignment.slot.lower)
    end = timezone.localtime(assignment.slot.upper)
    return start, end


def _slot_text(assignment, english: bool) -> str:
    start, end = _slot_parts(assignment)
    if english:
        return f"{start:%d %b %Y}, {start:%H:%M}–{end:%H:%M}"
    return f"{start:%d/%m/%Y} को {start:%H:%M}–{end:%H:%M} बजे"


def _dates_text(booking, english: bool) -> str:
    if english:
        return f"{booking.preferred_from:%d %b %Y} to {booking.preferred_to:%d %b %Y}"
    return f"{booking.preferred_from:%d/%m/%Y} से {booking.preferred_to:%d/%m/%Y} तक"


def has_slot(assignment) -> bool:
    return bool(assignment and assignment.slot.lower and assignment.slot.upper)


def booking_received(booking, position=None) -> str:
    """Staff created a booking (phone, walk-in or missed call). The bot's own bookings are confirmed in chat."""
    farmer = booking.farmer
    if is_english(farmer):
        text = (
            f"Hello {farmer.name}, we have received your {booking.machine_type} booking {booking_ref(booking)} "
            f"for {booking.village}, {format_decimal(booking.area_acres)} acres, {_dates_text(booking, True)}."
        )
        if position is not None:
            text += f" You are number {position} in the queue."
        return f"{text} We will message you when a machine is assigned. {sign(farmer)}"
    text = (
        f"नमस्ते {farmer.name} जी, आपकी {booking.machine_type} की बुकिंग {booking_ref(booking)} मिल गई है। "
        f"गाँव {booking.village}, {format_decimal(booking.area_acres)} एकड़, {_dates_text(booking, False)}।"
    )
    if position is not None:
        text += f" कतार में आपका नंबर {position} है।"
    return f"{text} मशीन तय होते ही हम बताएँगे। {sign(farmer)}"


def booking_edited(booking, changed) -> str:
    """Staff changed machine type, village, area or dates. ``changed`` is a list of field keys."""
    farmer = booking.farmer
    english = is_english(farmer)
    labels_en = {"machine": "machine", "village": "village", "area": "area", "dates": "dates"}
    labels_hi = {"machine": "मशीन", "village": "गाँव", "area": "क्षेत्रफल", "dates": "तारीख"}
    labels = labels_en if english else labels_hi
    which = ", ".join(labels[key] for key in changed)
    if english:
        return (
            f"Hello {farmer.name}, the {which} of booking {booking_ref(booking)} has changed. Now: "
            f"{booking.machine_type}, {booking.village}, {format_decimal(booking.area_acres)} acres, "
            f"{_dates_text(booking, True)}. {sign(farmer)}"
        )
    return (
        f"नमस्ते {farmer.name} जी, बुकिंग {booking_ref(booking)} में {which} बदला गया है। अब: "
        f"{booking.machine_type}, गाँव {booking.village}, {format_decimal(booking.area_acres)} एकड़, "
        f"{_dates_text(booking, False)}। {sign(farmer)}"
    )


def booking_queued(booking, position=None) -> str:
    """Staff moved a scheduled booking back to the queue."""
    farmer = booking.farmer
    if is_english(farmer):
        text = (
            f"Hello {farmer.name}, your {booking.machine_type} booking {booking_ref(booking)} is back in the queue. "
            "We will message you when a new time is set."
        )
        if position is not None:
            text += f" You are number {position} in the queue."
        return f"{text} {sign(farmer)}"
    text = (
        f"नमस्ते {farmer.name} जी, आपकी {booking.machine_type} की बुकिंग {booking_ref(booking)} कतार में वापस रखी गई है। "
        "नया समय तय होते ही बताया जाएगा।"
    )
    if position is not None:
        text += f" कतार में आपका नंबर {position} है।"
    return f"{text} {sign(farmer)}"


def scheduled(booking, assignment, changes=None) -> str:
    """A machine and operator are assigned. ``changes`` (a list of 'machine', 'operator', 'time') marks a replacement."""
    farmer = booking.farmer
    english = is_english(farmer)
    operator = assignment.operator
    machine = assignment.machine
    if changes:
        names_en = {"machine": "machine", "operator": "operator", "time": "time"}
        names_hi = {"machine": "मशीन", "operator": "ऑपरेटर", "time": "समय"}
        names = names_en if english else names_hi
        which = ", ".join(names[key] for key in changes)
        if english:
            head = f"Hello {farmer.name}, the {which} of booking {booking_ref(booking)} has changed. New details: "
        else:
            head = f"नमस्ते {farmer.name} जी, बुकिंग {booking_ref(booking)} में {which} बदला गया है। नई व्यवस्था: "
    elif english:
        head = f"Hello {farmer.name}, your booking {booking_ref(booking)} is confirmed: "
    else:
        head = f"नमस्ते {farmer.name} जी, आपकी बुकिंग {booking_ref(booking)} पक्की है: "
    if english:
        body = (
            f"{booking.machine_type} ({machine}), {_slot_text(assignment, True)}, village {booking.village}. "
            f"Operator: {operator} ({tel(operator.phone)})."
        )
    else:
        body = (
            f"{booking.machine_type} ({machine}), {_slot_text(assignment, False)}, गाँव {booking.village}। "
            f"ऑपरेटर: {operator} ({tel(operator.phone)})।"
        )
    return f"{head}{body} {sign(farmer)}"


def schedule_changes(previous, assignment) -> list:
    """What differs between the assignment a farmer already had and its replacement."""
    if previous is None:
        return ["time"]
    changes = []
    if previous.machine_id != assignment.machine_id:
        changes.append("machine")
    if previous.operator_id != assignment.operator_id:
        changes.append("operator")
    if (previous.slot.lower, previous.slot.upper) != (assignment.slot.lower, assignment.slot.upper):
        changes.append("time")
    return changes or ["time"]


def booking_cancelled(booking) -> str:
    farmer = booking.farmer
    if is_english(farmer):
        return (
            f"Hello {farmer.name}, your {booking.machine_type} booking {booking_ref(booking)} has been cancelled. "
            f"{sign(farmer)}"
        )
    return (
        f"नमस्ते {farmer.name} जी, आपकी {booking.machine_type} की बुकिंग {booking_ref(booking)} रद्द कर दी गई है। "
        f"{sign(farmer)}"
    )


def work_started(job) -> str:
    """The operator started the job: name, start time and start meter reading."""
    assignment = job.assignment
    booking = assignment.booking
    farmer = booking.farmer
    started = timezone.localtime(job.started_at)
    reading = format_decimal(job.start_hour_meter)
    if is_english(farmer):
        return (
            f"Hello {farmer.name}, work has started on booking {booking_ref(booking)}. Operator: {assignment.operator} "
            f"({tel(assignment.operator.phone)}), {assignment.machine}, started {started:%d %b %Y} at {started:%H:%M}, "
            f"meter reading {reading} hours. {sign(farmer)}"
        )
    return (
        f"नमस्ते {farmer.name} जी, बुकिंग {booking_ref(booking)} का काम शुरू हो गया है। ऑपरेटर: {assignment.operator} "
        f"({tel(assignment.operator.phone)}), मशीन: {assignment.machine}, शुरू: {started:%d/%m/%Y} को {started:%H:%M} बजे, "
        f"मीटर: {reading} घंटे। {sign(farmer)}"
    )


def bill_caption(bill, upi="") -> str:
    """Short caption for the bill PDF on Telegram."""
    farmer = bill.farmer
    balance = bill.balance
    due = f"{bill.due_date:%d %b %Y}" if is_english(farmer) else f"{bill.due_date:%d/%m/%Y}"
    if is_english(farmer):
        text = f"Bill {bill.number}: ₹{format_decimal(bill.total)} total, ₹{format_decimal(balance)} to pay, due {due}."
        text += f" Pay by UPI: {upi} or cash." if upi else " Pay in cash."
        return f"{text} {SIGNATURE_EN}"
    text = f"बिल {bill.number}: कुल ₹{format_decimal(bill.total)}, ₹{format_decimal(balance)} बाकी, देय तिथि {due}।"
    text += f" UPI से भुगतान करें: {upi} या नकद।" if upi else " नकद से भुगतान करें।"
    return f"{text} {SIGNATURE_HI}"


def bill_summary(bill, upi="") -> str:
    """Text version of the bill, sent when the PDF cannot be made or sent."""
    farmer = bill.farmer
    english = is_english(farmer)
    lines = []
    for line in bill.lines.order_by("pk"):
        lines.append(
            f"- {line.description}: {format_decimal(line.quantity)} × ₹{format_decimal(line.rate)} = ₹{format_decimal(line.amount)}"
        )
    due = f"{bill.due_date:%d %b %Y}" if english else f"{bill.due_date:%d/%m/%Y}"
    if english:
        head = f"Hello {farmer.name}, here is your bill {bill.number}."
        totals = (
            f"Total: ₹{format_decimal(bill.total)}. Paid: ₹{format_decimal(bill.amount_paid)}. "
            f"Balance: ₹{format_decimal(bill.balance)}. Due: {due}."
        )
        pay = f" Pay by UPI: {upi}." if upi else ""
        return "\n".join([head, *lines, totals + pay, SIGNATURE_EN])
    head = f"नमस्ते {farmer.name} जी, आपका बिल {bill.number} यह है।"
    totals = (
        f"कुल: ₹{format_decimal(bill.total)}। जमा: ₹{format_decimal(bill.amount_paid)}। "
        f"बाकी: ₹{format_decimal(bill.balance)}। देय तिथि: {due}।"
    )
    pay = f" UPI से भुगतान करें: {upi}।" if upi else ""
    return "\n".join([head, *lines, totals + pay, SIGNATURE_HI])


TOOL_KIND_NAMES = {
    "SPRAYER": ("स्प्रेयर", "Sprayer"),
    "PUMP": ("पंप", "Pump"),
    "OTHER": ("अन्य औज़ार", "Other tool"),
}


def _tool_kind(kind: str, english: bool) -> str:
    hindi_name, english_name = TOOL_KIND_NAMES.get(kind, (kind, kind))
    return english_name if english else hindi_name


def _rupees(value) -> str:
    return f"₹{format_decimal(value)}"


def tool_request_received(request, *, daily_rate, deposit) -> str:
    """The farmer's tool request is saved. Pickup happens at the office with the deposit."""
    farmer = request.farmer
    english = is_english(farmer)
    ref = f"TR-{request.pk}"
    kind = _tool_kind(request.kind, english)
    if english:
        return (
            f"Hello {farmer.name}, we have received your {kind.lower()} request {ref} for "
            f"{request.start_date:%d %b %Y} to {request.due_back:%d %b %Y} ({request.days} days, "
            f"about {_rupees(daily_rate * request.days)} rent). Come to the office with {_rupees(deposit)} "
            f"deposit to collect it; the deposit is returned when you bring the tool back. {sign(farmer)}"
        )
    return (
        f"नमस्ते {farmer.name} जी, आपका {kind} का अनुरोध {ref} मिल गया है: "
        f"{request.start_date:%d/%m/%Y} से {request.due_back:%d/%m/%Y} तक ({request.days} दिन, "
        f"लगभग {_rupees(daily_rate * request.days)} किराया)। लेने के लिए दफ्तर आकर {_rupees(deposit)} "
        f"जमा करें; औज़ार लौटाने पर जमा राशि वापस मिलेगी। {sign(farmer)}"
    )


def tool_handed_over(checkout) -> str:
    """Staff handed the tool over and collected the deposit."""
    farmer = checkout.farmer
    english = is_english(farmer)
    name = checkout.tool.name
    deposit = _rupees(checkout.deposit_collected)
    if english:
        return (
            f"Hello {farmer.name}, {name} has been handed over to you. Please return it by "
            f"{checkout.due_back:%d %b %Y}. Deposit of {deposit} collected; it comes back when the tool is returned. "
            f"Each late day is charged at the daily rate. {sign(farmer)}"
        )
    return (
        f"नमस्ते {farmer.name} जी, {name} आपको दे दिया गया है। कृपया {checkout.due_back:%d/%m/%Y} तक लौटाएँ। "
        f"{deposit} जमा राशि ली गई है; औज़ार लौटाने पर वापस मिलेगी। देर होने पर हर दिन का किराया लगेगा। {sign(farmer)}"
    )


def tool_deposit_refunded(refund, checkout) -> str:
    """A part of the deposit was handed back. Shows what was kept (late fee, damage) and what is left."""
    farmer = checkout.farmer
    english = is_english(farmer)
    name = checkout.tool.name
    remaining = checkout.deposit_refund_remaining
    if english:
        return (
            f"Hello {farmer.name}, {_rupees(refund.amount)} of the deposit for {name} was refunded by "
            f"{refund.get_method_display().lower()}. Late fee {_rupees(checkout.late_fee)}, damage deduction "
            f"{_rupees(checkout.damage_deduction)}, still to refund {_rupees(remaining)}. {sign(farmer)}"
        )
    return (
        f"नमस्ते {farmer.name} जी, {name} की जमा राशि में से {_rupees(refund.amount)} "
        f"{refund.get_method_display()} से लौटाए गए। देर शुल्क {_rupees(checkout.late_fee)}, "
        f"नुकसान की कटौती {_rupees(checkout.damage_deduction)}, बाकी वापस देना है {_rupees(remaining)}। {sign(farmer)}"
    )


def tool_request_cancelled(request) -> str:
    """Staff cancelled an open tool request."""
    farmer = request.farmer
    ref = f"TR-{request.pk}"
    if is_english(farmer):
        return (
            f"Hello {farmer.name}, your tool request {ref} has been cancelled. "
            f"Please contact the office if you still need the tool. {sign(farmer)}"
        )
    return (
        f"नमस्ते {farmer.name} जी, आपका औज़ार का अनुरोध {ref} रद्द कर दिया गया है। "
        f"औज़ार अब भी चाहिए तो दफ्तर से संपर्क करें। {sign(farmer)}"
    )
