from django.conf import settings
from django.contrib import messages
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from config.page_views import list_page
from core.roles import staff_required
from dashboard.templatetags.ks import inr
from notifications.messages import bill_reminder, normalize_phone, whatsapp_url
from notifications.models import NotificationLog
from .forms import BillFilters, PaymentForm
from .models import Bill
from .queries import UNPAID, collection_summary, with_balances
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
    queryset = queryset.annotate(can_collect=can_collect, overdue=can_collect & Q(due_date__lt=today))
    empty_message = "No bills match these filters." if Bill.objects.exists() else "Bills appear here once jobs are billed."
    return list_page(request, "billing/list", queryset, filters, heading="Money",
                     money=collection_summary(unpaid, today), empty_message=empty_message)


@staff_required
@require_http_methods(["GET", "POST"])
def bill_detail(request, pk):
    if request.method == "POST":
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
                messages.success(request, f"Payment of {inr(payment.amount)} recorded for {bill.number}.")
                return redirect("billing:detail", pk=pk)
    else:
        form = None
    bill = get_object_or_404(with_balances(Bill.objects.select_related("farmer__village")), pk=pk)
    can_collect = bill.status in UNPAID and bill.outstanding > 0
    if form is None and can_collect:
        form = PaymentForm(balance=bill.outstanding, initial={"amount": bill.outstanding, "paid_at": timezone.localtime()})
    reminder_at = None
    if can_collect:
        # The existing log has no bill FK. The exact bill number and delimiter
        # identify this bill even across payments and multiple bills per farmer.
        reminder_at = NotificationLog.objects.filter(
            farmer=bill.farmer, channel=NotificationLog.Channel.WHATSAPP, template_key="bill_reminder",
            status=NotificationLog.Status.SENT, text__contains=f"बिल {bill.number} के ₹", sent_at__isnull=False,
        ).order_by("-sent_at").values_list("sent_at", flat=True).first()
    return render(request, "billing/detail.html", {
        "bill": bill, "form": form, "lines": bill.lines.select_related("job__assignment"),
        "payments": bill.payments.all(), "can_collect": can_collect,
        "can_remind": can_collect and normalize_phone(bill.farmer.phone),
        "reminder_at": reminder_at, "upi_vpa": settings.UPI_VPA,
        "qr_svg": payment_qr(bill) if can_collect and settings.UPI_VPA else "",
        "overdue": can_collect and bill.due_date < timezone.localdate(),
    })


@staff_required
@require_POST
def remind(request, pk):
    with transaction.atomic():
        bill = get_object_or_404(Bill.objects.select_for_update(), pk=pk)
        balance = bill.balance
        if bill.status not in UNPAID or balance <= 0:
            return redirect("billing:detail", pk=pk)
        text = bill_reminder(bill, balance, settings.UPI_VPA)
        url = whatsapp_url(bill.farmer.phone, text)
        if not url:
            messages.error(request, "Add a valid Indian mobile number before opening WhatsApp.")
            return redirect("billing:detail", pk=pk)
        NotificationLog.objects.create(
            farmer=bill.farmer, channel=NotificationLog.Channel.WHATSAPP,
            template_key="bill_reminder", text=text, status=NotificationLog.Status.SENT, sent_at=timezone.now(),
        )
    return redirect(url)
