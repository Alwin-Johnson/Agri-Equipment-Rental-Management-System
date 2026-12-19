"""Owner actions on the Business page: CSV export, loan payments and subsidy claim steps."""

import csv
from decimal import Decimal

from django import forms
from django.contrib import messages
from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST, require_safe

from billing.models import Loan, LoanPayment, SubsidyClaim
from core.roles import owner_required
from .analytics import business_analytics
from .business import PERIODS
from .templatetags.ks import inr

CSV_COLUMNS = ("Machine", "Income", "Diesel", "Service", "Operator pay", "Booked hours", "Profit")
# Safe next steps only: a claim moves forward, never back.
CLAIM_STEPS = {
    SubsidyClaim.Status.DRAFT: [(SubsidyClaim.Status.SUBMITTED, "Mark submitted")],
    SubsidyClaim.Status.SUBMITTED: [
        (SubsidyClaim.Status.APPROVED, "Mark approved"), (SubsidyClaim.Status.REJECTED, "Mark rejected"),
    ],
    SubsidyClaim.Status.APPROVED: [(SubsidyClaim.Status.RECEIVED, "Mark received")],
}


def claim_steps(claim):
    return [(status.value, label) for status, label in CLAIM_STEPS.get(claim.status, [])]


def back_to(request, tab="loans"):
    period = request.POST.get("period") or request.GET.get("period") or "week"
    return redirect(f"{reverse('business')}?period={period if period in PERIODS else 'week'}&tab={tab}")


def csv_safe(text):
    """Stop a spreadsheet reading a name that starts with = + - or @ as a formula."""
    text = str(text)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


@owner_required
@require_safe
def business_export(request):
    """The current period's per-machine figures as CSV (amounts are plain two-decimal numbers)."""
    period = request.GET.get("period", "week")
    if period not in PERIODS:
        period = "week"
    today = timezone.localdate()
    rows = business_analytics(today, period)["machine_rows"]
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="khetsaathi-business-{period}-{today:%Y-%m-%d}.csv"'
    writer = csv.writer(response)
    writer.writerow(CSV_COLUMNS)
    for row in rows:
        writer.writerow([
            csv_safe(row["machine"].name), f"{row['income']:.2f}", f"{row['diesel']:.2f}", f"{row['service']:.2f}",
            f"{row['pay']:.2f}", f"{row['booked']:.2f}", f"{row['profit']:.2f}",
        ])
    return response


class LoanPaymentForm(forms.ModelForm):
    class Meta:
        model = LoanPayment
        fields = ["paid_on", "amount"]
        labels = {"paid_on": "Paid on", "amount": "Amount (₹)"}
        widgets = {"paid_on": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"})}

    def clean_paid_on(self):
        day = self.cleaned_data["paid_on"]
        if day > timezone.localdate():
            raise forms.ValidationError("A payment can't be dated in the future.")
        return day

    def clean_amount(self):
        amount = self.cleaned_data["amount"]
        if amount <= 0:
            raise forms.ValidationError("Enter an amount greater than zero.")
        return amount


def payment_form(loan, data=None):
    return LoanPaymentForm(data, initial={"paid_on": timezone.localdate(), "amount": loan.emi_amount})


@owner_required
@require_POST
def record_loan_payment(request, pk):
    loan = get_object_or_404(Loan.objects.select_related("machine"), pk=pk)
    form = LoanPaymentForm(request.POST)
    if form.is_valid():
        payment = form.save(commit=False)
        payment.loan = loan
        payment.save()
        messages.success(request, f"Recorded {inr(payment.amount)} for the {loan.lender} loan on {payment.paid_on.day} {payment.paid_on:%b %Y}.")
    else:
        detail = " ".join(error for errors in form.errors.values() for error in errors)
        messages.error(request, f"The payment was not saved. {detail}")
    return back_to(request)


@owner_required
@require_POST
def advance_subsidy_claim(request, pk):
    target = request.POST.get("status", "")
    with transaction.atomic():
        claim = get_object_or_404(SubsidyClaim.objects.select_for_update().select_related("machine"), pk=pk)
        if target not in {value for value, _ in claim_steps(claim)}:
            messages.error(request, f"A {claim.get_status_display().lower()} claim can't be changed to that status.")
            return back_to(request)
        claim.status = target
        update = ["status"]
        today = timezone.localdate()
        if target == SubsidyClaim.Status.SUBMITTED and claim.submitted_on is None:
            claim.submitted_on = today
            update.append("submitted_on")
        if target == SubsidyClaim.Status.RECEIVED:
            claim.received_on = today
            update.append("received_on")
        claim.save(update_fields=update)
    messages.success(request, f"{claim.scheme} claim for {claim.machine} is now {claim.get_status_display().lower()}.")
    return back_to(request)
