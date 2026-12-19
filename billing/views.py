from collections import defaultdict
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_safe

from config.page_views import list_page
from dashboard.templatetags.ks import inr
from .forms import BillFilters, PaymentForm
from .models import Bill
from .queries import UNPAID, with_balances


def collection_summary(bills, today):
    total = overdue = Decimal(0)
    farmers = set()
    villages = defaultdict(Decimal)
    for bill in bills:
        total += bill.outstanding
        farmers.add(bill.farmer_id)
        villages[bill.farmer.village] += bill.outstanding
        if bill.due_date < today:
            overdue += bill.outstanding
    return {
        "total": total, "overdue": overdue, "farmer_count": len(farmers),
        "villages": sorted(villages.items(), key=lambda entry: (-entry[1], entry[0].name, entry[0].pk)),
    }


@login_required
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
    queryset = queryset.annotate(overdue=Q(status__in=UNPAID, due_date__lt=today, outstanding__gt=0))
    empty_message = "No bills match these filters." if Bill.objects.exists() else "Bills appear here once jobs are billed."
    return list_page(request, "billing/list", queryset, filters, heading="Money",
                     introduction="Review bills, outstanding dues and payments.",
                     money=collection_summary(unpaid, today), empty_message=empty_message)


@login_required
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
    if form is None and bill.status in UNPAID and bill.outstanding > 0:
        form = PaymentForm(balance=bill.outstanding, initial={"amount": bill.outstanding, "paid_at": timezone.localtime()})
    return render(request, "billing/detail.html", {
        "bill": bill, "form": form, "lines": bill.lines.select_related("job__assignment"),
        "payments": bill.payments.all(),
        "overdue": bill.status in UNPAID and bill.outstanding > 0 and bill.due_date < timezone.localdate(),
    })
