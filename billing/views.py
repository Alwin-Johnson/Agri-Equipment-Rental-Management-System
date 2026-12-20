from django.conf import settings
from django.contrib import messages
from django.db import transaction
from django.db.models import Q
from django.db.models.functions import Coalesce
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from config.page_views import list_page
from core.models import Farmer
from core.roles import staff_required
from dashboard.templatetags.ks import inr
from notifications.messages import bill_reminder, dispute_resolved, normalize_phone, payment_received, whatsapp_url
from notifications.models import NotificationLog
from notifications.presentation import is_whatsapp_handoff
from notifications.reminders import due_reminder_count, run_due_reminders
from notifications.service import bill_handoff, notify
from operations.models import Job
from operations.proof import job_proof
from .forms import BillFilters, DisputeForm, PaymentForm
from .models import Bill
from .pdf import bill_pdf, statement_html, statement_pdf
from .queries import UNPAID, collection_summary, in_dispute, with_balances
from .upi import payment_qr


@staff_required
@require_safe
def bills(request):
    today = timezone.localdate()
    query = request.GET.copy()
    query.setdefault("status", "unpaid")
    filters = BillFilters(query, label_suffix="")
    filters.is_valid()
    data = filters.cleaned_data
    queryset = with_balances(Bill.objects.select_related("farmer__village"))
    unpaid = queryset.filter(status__in=UNPAID, outstanding__gt=0)
    status = data.get("status") or "unpaid"
    if status == "unpaid":
        queryset = unpaid
    elif status != "all":
        queryset = queryset.filter(status=status)
    if data.get("overdue"):
        queryset = queryset.filter(status__in=UNPAID, due_date__lt=today, outstanding__gt=0)
    if village := data.get("village"):
        queryset = queryset.filter(farmer__village=village)
    if term := data.get("q"):
        queryset = queryset.filter(Q(farmer__name__icontains=term) | Q(farmer__phone__icontains=term))
    can_collect = Q(status__in=UNPAID, outstanding__gt=0)
    queryset = queryset.annotate(can_collect=can_collect, overdue=can_collect & Q(due_date__lt=today), disputed=in_dispute())
    empty_message = "No bills match these filters." if Bill.objects.exists() else "Bills appear here once jobs are billed."
    partial = request.headers.get("HX-Request") == "true" and not request.headers.get("HX-History-Restore-Request")
    return list_page(
        request, "billing/list", queryset, filters, heading="Money", eyebrow="Bills and payments",
        tab="dues" if request.GET.get("view") == "dues" else "bills",
        money=collection_summary(unpaid, today), empty_message=empty_message,
        due_count=None if partial else due_reminder_count(),
    )


def disputed_line(bill):
    # ponytail: one job per bill today; with combined bills, pick the line from the dispute form.
    return bill.lines.filter(job__farmer_confirmation=Job.FarmerConfirmation.DISPUTED).select_related("job__assignment__operator").first()


@staff_required
@require_http_methods(["GET", "POST"])
def bill_detail(request, pk):
    if request.method == "GET":
        return detail_page(request, pk)
    with transaction.atomic():
        bill = get_object_or_404(Bill.objects.select_for_update(), pk=pk)
        balance = bill.balance
        if bill.status not in UNPAID or balance <= 0:
            return redirect("billing:detail", pk=pk)
        form = PaymentForm(request.POST, balance=balance)
        if form.is_valid():
            payment = form.save(commit=False)
            payment.bill = bill
            payment.save()
            bill.status = Bill.Status.PAID if payment.amount == balance else Bill.Status.PARTLY_PAID
            bill.save(update_fields=["status"])
            text = payment_received(bill, payment.amount, balance - payment.amount)
            transaction.on_commit(lambda: notify(farmer=bill.farmer, template_key=f"payment_received:{payment.pk}", text=text))
            messages.success(request, f"Payment of {inr(payment.amount)} recorded for {bill.number}.")
            return redirect("billing:detail", pk=pk)
    return detail_page(request, pk, form=form)


@staff_required
@require_safe
def bill_pdf_view(request, pk):
    bill = get_object_or_404(Bill.objects.select_related("farmer__village__district"), pk=pk)
    disposition = "attachment" if request.GET.get("download") else "inline"
    response = HttpResponse(bill_pdf(bill), content_type="application/pdf")
    response["Content-Disposition"] = f'{disposition}; filename="{bill.number}.pdf"'
    return response


@staff_required
@require_safe
def farmer_statement(request, pk):
    """Everything a farmer still owes in one page; ?pdf=1 downloads it as a PDF."""
    farmer = get_object_or_404(Farmer.objects.select_related("village__district"), pk=pk)
    if request.GET.get("pdf"):
        response = HttpResponse(statement_pdf(farmer), content_type="application/pdf")
        response["Content-Disposition"] = f'attachment; filename="statement-{farmer.pk}.pdf"'
        return response
    url = reverse("billing:statement", args=[pk])
    return HttpResponse(statement_html(farmer, back_url=reverse("core:farmer-detail", args=[pk]), pdf_url=f"{url}?pdf=1"))


@staff_required
@require_POST
def resolve_dispute(request, pk):
    with transaction.atomic():
        bill = Bill.objects.select_for_update().filter(in_dispute(), pk=pk).first()
        if bill is None:
            return redirect("billing:detail", pk=pk)
        line = disputed_line(bill)
        paid = bill.amount_paid
        form = DisputeForm(request.POST, line=line, paid=paid)
        if form.is_valid():
            line.quantity = form.cleaned_data["quantity"]
            line.save()
            total = bill.total
            if total == paid:
                bill.status = Bill.Status.PAID if paid else Bill.Status.CANCELLED
            else:
                bill.status = Bill.Status.PARTLY_PAID if paid else Bill.Status.ISSUED
            bill.dispute_note = form.cleaned_data["note"]
            bill.dispute_resolved_at = timezone.now()
            bill.save(update_fields=["status", "dispute_note", "dispute_resolved_at"])
            text = dispute_resolved(bill, total, total - paid)
            transaction.on_commit(lambda: notify(farmer=bill.farmer, template_key=f"dispute_resolved:{bill.pk}", text=text))
            messages.success(request, f"Dispute on {bill.number} resolved. The bill is now {inr(total)}.")
            return redirect("billing:detail", pk=pk)
    return detail_page(request, pk, dispute_form=form)


def detail_page(request, pk, form=None, dispute_form=None):
    bill = get_object_or_404(
        with_balances(Bill.objects.select_related("farmer__village")).annotate(disputed=in_dispute()), pk=pk,
    )
    can_collect = bill.status in UNPAID and bill.outstanding > 0
    if form is None and can_collect:
        form = PaymentForm(balance=bill.outstanding, initial={"amount": bill.outstanding, "paid_at": timezone.localtime()})
    dispute_job = None
    if bill.disputed or bill.dispute_resolved_at:
        line = disputed_line(bill)
        dispute_job = line.job if line else None
        if bill.disputed and dispute_form is None:
            dispute_form = DisputeForm(line=line, paid=bill.paid_amount, initial={"quantity": line.quantity})
    reminders = NotificationLog.objects.filter(farmer_id=bill.farmer_id).filter(
        Q(template_key=f"bill_reminder:{bill.pk}") | bill_handoff(bill)
    )
    latest_attempt = reminders.first()
    last_reminder = (
        reminders.filter(status=NotificationLog.Status.SENT)
        .annotate(contacted_at=Coalesce("sent_at", "created_at"))
        .order_by("-contacted_at", "-pk")
        .first()
    )
    last_reminder_label = ""
    if last_reminder:
        if is_whatsapp_handoff(last_reminder):
            last_reminder_label = "opened in WhatsApp"
        elif latest_attempt.status in (NotificationLog.Status.NO_CHANNEL, NotificationLog.Status.FAILED):
            last_reminder_label = f"previously sent via {last_reminder.get_channel_display()}"
        else:
            last_reminder_label = f"sent on {last_reminder.get_channel_display()}"
    lines = list(bill.lines.select_related("job__assignment__booking"))
    proof_items, seen_jobs = [], set()
    for line in lines:
        if line.job_id and line.job_id not in seen_jobs:
            seen_jobs.add(line.job_id)
            proof_items.append({"job": line.job, "proof": job_proof(line.job)})
    return render(request, "billing/detail.html", {
        "bill": bill, "form": form, "lines": lines, "proof_items": proof_items,
        "payments": bill.payments.all(), "can_collect": can_collect,
        "can_remind": can_collect and not bill.disputed,
        "dispute_form": dispute_form, "dispute_job": dispute_job,
        "can_use_fallback": (
            can_collect and not bill.disputed and latest_attempt and latest_attempt.status in (NotificationLog.Status.NO_CHANNEL, NotificationLog.Status.FAILED)
            and normalize_phone(bill.farmer.phone)
        ),
        "last_reminder": last_reminder, "last_reminder_label": last_reminder_label, "upi_vpa": settings.UPI_VPA,
        "qr_svg": payment_qr(bill) if can_collect and settings.UPI_VPA else "",
        "overdue": can_collect and bill.due_date < timezone.localdate(),
    })


def send_bill_reminder(request, bill, text):
    log = notify(farmer=bill.farmer, template_key=f"bill_reminder:{bill.pk}", text=text)
    channel = log.get_channel_display()
    if log.status == NotificationLog.Status.SENT:
        messages.success(request, f"Reminder sent on {channel} to {bill.farmer}.")
    elif log.error == "Farmer has not linked Telegram":
        messages.warning(request, f"{bill.farmer} hasn't linked Telegram.")
    elif log.error == "Farmer has no valid Indian mobile number":
        messages.warning(request, f"{bill.farmer} doesn't have a valid Indian mobile number.")
    elif log.status == NotificationLog.Status.NO_CHANNEL:
        messages.warning(request, f"{channel} is unavailable. {log.error}.")
    else:
        messages.warning(request, f"Couldn't send the reminder on {channel} to {bill.farmer}.")


@staff_required
@require_POST
def remind(request, pk):
    with transaction.atomic():
        bill = get_object_or_404(Bill.objects.select_for_update(), pk=pk)
        balance = bill.balance
        if bill.status not in UNPAID or balance <= 0 or Bill.objects.filter(in_dispute(), pk=pk).exists():
            return redirect("billing:detail", pk=pk)
        text = bill_reminder(bill, balance, settings.UPI_VPA)
        transaction.on_commit(lambda: send_bill_reminder(request, bill, text))
    return redirect("billing:detail", pk=pk)


@staff_required
@require_POST
def remind_whatsapp(request, pk):
    with transaction.atomic():
        bill = get_object_or_404(Bill.objects.select_for_update(), pk=pk)
        balance = bill.balance
        if bill.status not in UNPAID or balance <= 0 or Bill.objects.filter(in_dispute(), pk=pk).exists():
            return redirect("billing:detail", pk=pk)
        text = bill_reminder(bill, balance, settings.UPI_VPA)
        url = whatsapp_url(bill.farmer.phone, text)
        if not url:
            messages.warning(request, "Add a valid Indian mobile number before opening WhatsApp.")
            return redirect("billing:detail", pk=pk)
        NotificationLog.objects.create(
            farmer=bill.farmer, channel=NotificationLog.Channel.WHATSAPP,
            template_key="bill_reminder", text=text, status=NotificationLog.Status.SENT, sent_at=timezone.now(),
        )
    return redirect(url)


@staff_required
@require_POST
def remind_due(request):
    transaction.on_commit(lambda: messages.info(request, run_due_reminders()))
    return redirect("billing:list")
