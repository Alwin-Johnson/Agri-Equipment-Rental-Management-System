"""Farmer booking history, cancellations and unpaid bills."""

from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.exceptions import ValidationError
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from billing.models import Bill
from billing.pdf import bill_pdf, statement_pdf
from billing.queries import UNPAID, with_balances
from bookings.models import Booking
from bookings.services import booking_summary_text, farmer_bookings, farmer_cancel_booking
from bookings.status import InvalidTransition
from bot.handlers.access import require_linked_farmer, farmer_language
from bot.keyboards import back_button, back_only_keyboard, farmer_menu
from bot.language import pick
from bot.services.screen import show
from core.models import Farmer
from dashboard.templatetags.ks import inr


def _own_cancellable_booking(farmer_id: int, booking_id: int) -> Booking | None:
    return Booking.objects.filter(
        pk=booking_id,
        farmer_id=farmer_id,
        status__in=(Booking.Status.REQUESTED, Booking.Status.QUEUED),
    ).first()


def _cancel_booking_sync(farmer_id: int, booking_id: int) -> tuple[bool, str]:
    farmer = Farmer.objects.get(pk=farmer_id)
    booking = Booking.objects.filter(pk=booking_id).first()
    if booking is None:
        return False, "not_found"
    try:
        farmer_cancel_booking(farmer, booking)
    except (ValidationError, InvalidTransition):
        return False, "not_allowed"
    return True, "cancelled"


def _unpaid_bills_for_farmer(farmer_id: int) -> list[Bill]:
    return list(
        with_balances(Bill.objects.filter(farmer_id=farmer_id, status__in=UNPAID))
        .filter(outstanding__gt=0)
        .order_by("due_date", "pk")
    )


def _own_bill_pdf(farmer_id: int, bill_id: int) -> tuple[str, bytes] | None:
    """The PDF of a bill, but only when it belongs to this farmer."""
    bill = Bill.objects.select_related("farmer__village__district").filter(pk=bill_id, farmer_id=farmer_id).first()
    if bill is None:
        return None
    return bill.number, bill_pdf(bill)


async def send_bill_pdf(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle bill:pdf:<id>: send the farmer's own bill as a new message, never someone else's."""
    query = update.callback_query
    farmer = await require_linked_farmer(update, context)
    if farmer is None:
        await query.answer()
        return
    lang = farmer_language(context)
    bill_id = int(query.data.rsplit(":", 1)[1])
    result = await sync_to_async(_own_bill_pdf, thread_sensitive=True)(farmer.pk, bill_id)
    if result is None:
        await query.answer(pick(lang, "यह बिल नहीं मिला।", "That bill was not found."), show_alert=True)
        return
    await query.answer(pick(lang, "बिल भेज रहे हैं…", "Sending your bill…"))
    number, pdf = result
    await context.bot.send_document(
        chat_id=update.effective_chat.id,
        document=pdf,
        filename=f"{number}.pdf",
        caption=pick(lang, f"बिल {number}", f"Bill {number}"),
    )


def _statement_pdf(farmer_id: int) -> bytes:
    return statement_pdf(Farmer.objects.select_related("village__district").get(pk=farmer_id))


async def send_statement_pdf(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle bill:statement: send all of the farmer's unpaid bills as one PDF."""
    query = update.callback_query
    farmer = await require_linked_farmer(update, context)
    if farmer is None:
        await query.answer()
        return
    lang = farmer_language(context)
    await query.answer(pick(lang, "विवरण भेज रहे हैं…", "Sending your statement…"))
    pdf = await sync_to_async(_statement_pdf, thread_sensitive=True)(farmer.pk)
    await context.bot.send_document(
        chat_id=update.effective_chat.id,
        document=pdf,
        filename=f"statement-{farmer.pk}.pdf",
        caption=pick(lang, "सभी बाकी बिल एक साथ", "All your unpaid bills in one statement"),
    )


async def show_my_bookings(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """List the farmer's recent bookings with cancel buttons for open ones."""
    farmer = await require_linked_farmer(update, context)
    if farmer is None:
        return
    lang = farmer_language(context)
    bookings = await sync_to_async(farmer_bookings, thread_sensitive=True)(farmer)
    if not bookings:
        await show(context,
            chat_id=update.effective_chat.id,
            text=pick(lang, "अभी आपकी कोई बुकिंग नहीं है।", "You have no bookings yet."),
            reply_markup=back_only_keyboard(lang),
        )
        return

    lines = [pick(lang, "आपकी बुकिंग:", "Your bookings:")]
    buttons = []
    for booking in bookings:
        lines.append(booking_summary_text(booking, lang))
        if booking.status in (Booking.Status.REQUESTED, Booking.Status.QUEUED):
            buttons.append([
                InlineKeyboardButton(
                    pick(lang, f"रद्द करें #{booking.pk}", f"Cancel #{booking.pk}"),
                    callback_data=f"bk:cancel:{booking.pk}",
                )
            ])
    await show(context,
        chat_id=update.effective_chat.id,
        text="\n".join(lines),
        reply_markup=InlineKeyboardMarkup(buttons + [[back_button(lang, "menu:home")]]),
    )


async def booking_cancel_action(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle bk:cancel:<id>, bk:cancel_yes:<id>, and bk:cancel_no:<id> callbacks."""
    query = update.callback_query
    await query.answer()

    farmer = await require_linked_farmer(update, context)
    if farmer is None:
        return
    lang = farmer_language(context)
    _, action, raw_id = query.data.split(":")
    booking_id = int(raw_id)

    if action == "cancel":
        booking = await sync_to_async(_own_cancellable_booking, thread_sensitive=True)(
            farmer.pk, booking_id
        )
        if booking is None:
            await show(context,
                chat_id=update.effective_chat.id,
                text=pick(lang, "यह बुकिंग रद्द नहीं की जा सकती।", "This booking cannot be cancelled."),
                reply_markup=farmer_menu(lang),
            )
            return
        await show(context,
            chat_id=update.effective_chat.id,
            text=pick(
                lang,
                f"क्या आप वाकई बुकिंग #{booking.pk} रद्द करना चाहते हैं?",
                f"Are you sure you want to cancel booking #{booking.pk}?",
            ),
            reply_markup=InlineKeyboardMarkup([
                [
                    InlineKeyboardButton(pick(lang, "हाँ", "Yes"), callback_data=f"bk:cancel_yes:{booking.pk}"),
                    InlineKeyboardButton(pick(lang, "नहीं", "No"), callback_data=f"bk:cancel_no:{booking.pk}"),
                ],
                [back_button(lang, "menu:bookings")],
            ]),
        )
        return

    if action == "cancel_yes":
        ok, _ = await sync_to_async(_cancel_booking_sync, thread_sensitive=True)(
            farmer.pk, booking_id
        )
        if ok:
            text = pick(
                lang,
                f"बुकिंग #{booking_id} रद्द कर दी गई है।",
                f"Booking #{booking_id} has been cancelled.",
            )
        else:
            text = pick(lang, "यह बुकिंग रद्द नहीं की जा सकती।", "This booking cannot be cancelled.")
        await show(context, chat_id=update.effective_chat.id, text=text, reply_markup=farmer_menu(lang))
        return

    await show(context,
        chat_id=update.effective_chat.id,
        text=pick(lang, f"बुकिंग #{booking_id} बनी रहेगी।", f"Booking #{booking_id} is kept."),
        reply_markup=farmer_menu(lang),
    )


async def show_my_bills(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """List unpaid bills and the configured UPI ID (read-only)."""
    farmer = await require_linked_farmer(update, context)
    if farmer is None:
        return
    lang = farmer_language(context)
    bills = await sync_to_async(_unpaid_bills_for_farmer, thread_sensitive=True)(farmer.pk)
    if not bills:
        await show(context,
            chat_id=update.effective_chat.id,
            text=pick(lang, "आपका कोई बिल बाकी नहीं है।", "You have no unpaid bills."),
            reply_markup=back_only_keyboard(lang),
        )
        return

    lines = [pick(lang, "आपके बाकी बिल:", "Your unpaid bills:")]
    buttons = []
    for bill in bills:
        buttons.append([InlineKeyboardButton(
            pick(lang, f"📄 पीडीएफ़ {bill.number}", f"📄 PDF {bill.number}"), callback_data=f"bill:pdf:{bill.pk}",
        )])
        balance = inr(bill.outstanding)
        if lang.lower().startswith("hi"):
            lines.append(f"• {bill.number}: {balance} बाकी (देय तिथि {bill.due_date:%d/%m/%Y})")
        else:
            lines.append(f"• {bill.number}: {balance} due (due {bill.due_date:%d/%m/%Y})")
    if settings.UPI_VPA:
        lines.append(
            pick(
                lang,
                f"UPI से भुगतान करें: {settings.UPI_VPA}",
                f"Pay via UPI: {settings.UPI_VPA}",
            )
        )
    if len(bills) > 1:
        buttons.append([InlineKeyboardButton(
            pick(lang, "📄 सभी बिल एक साथ", "📄 All bills in one statement"), callback_data="bill:statement",
        )])
    await show(
        context, chat_id=update.effective_chat.id, text="\n".join(lines),
        reply_markup=InlineKeyboardMarkup(buttons + [[back_button(lang, "menu:home")]]),
    )
