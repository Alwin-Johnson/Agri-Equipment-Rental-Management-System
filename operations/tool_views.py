"""Staff pages for small tools: list, check-out, return with a live preview, reminders and repair."""

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from core.roles import staff_required
from notifications.models import NotificationLog
from notifications.reminders import TOOL_REMINDER_PERIOD, send_overdue_tool_reminder
from .forms import ToolCheckoutForm, ToolDepositRefundForm, ToolForm, ToolReturnForm
from .models import Tool, ToolCheckout
from .tool_requests import check_out_request, open_request, open_requests, staff_cancel_request
from .tool_services import active_checkouts, checkout_tool, record_deposit_refund, return_preview, return_tool


@staff_required
@require_GET
def tool_list(request):
    checkouts = {checkout.tool_id: checkout for checkout in active_checkouts()}
    rows = [{"tool": tool, "checkout": checkouts.get(tool.pk)} for tool in Tool.objects.order_by("name", "pk")]
    pending_refunds = ToolCheckout.objects.filter(
        returned_at__isnull=False,
        deposit_collected__gt=F("damage_deduction") + F("deposit_refunded"),
    ).select_related("tool", "farmer").order_by("-returned_at", "-pk")
    return render(request, "tools/list.html", {
        "rows": rows,
        "requests": open_requests(),
        "pending_refunds": pending_refunds,
        "overdue_count": sum(1 for row in rows if row["checkout"] and row["checkout"].is_overdue),
    })


@staff_required
@require_http_methods(["GET", "POST"])
def tool_edit(request, pk=None):
    tool = get_object_or_404(Tool, pk=pk) if pk is not None else Tool()
    form = ToolForm(request.POST if request.method == "POST" else None, instance=tool)
    if form.is_valid():
        tool = form.save()
        messages.success(request, f"Tool saved: {tool.name}.")
        return redirect("tools:list")
    return render(request, "includes/edit_page.html", {
        "form": form, "heading": "Edit tool" if pk else "Add a tool",
        "introduction": "The rate and deposit apply to new check-outs. Existing ones keep the rate they started with.",
        "save_label": "Save tool", "cancel_url": reverse("tools:list"),
    })


@staff_required
@require_http_methods(["GET", "POST"])
def tool_checkout(request):
    initial = {}
    if request.GET.get("tool", "").isdigit():
        initial["tool"] = request.GET["tool"]
    if request.GET.get("farmer", "").isdigit():
        initial["farmer"] = request.GET["farmer"]
    introduction = "The tool’s deposit is collected now. Late days are charged when it comes back."
    tool_request = None
    if request.method == "GET" and request.GET.get("request", "").isdigit():
        tool_request = open_request(int(request.GET["request"]))
        if tool_request is not None:
            # Prefill from the farmer's request: the first free tool of the kind, due back on the last rental day.
            free = Tool.objects.filter(kind=tool_request.kind, status=Tool.Status.AVAILABLE).order_by("name", "pk").first()
            initial.update({"farmer": tool_request.farmer_id, "due_back": tool_request.due_back, "tool_request": tool_request.pk})
            if free is not None:
                initial["tool"] = free.pk
            introduction = (
                f"Handing over for request TR-{tool_request.pk}: {tool_request.get_kind_display().lower()} from "
                f"{tool_request.start_date:%d %b %Y} for {tool_request.days} day(s). The deposit is collected now."
            )
    form = ToolCheckoutForm(request.POST if request.method == "POST" else None, initial=initial)
    if request.method == "POST" and form.is_valid():
        request_pk = form.cleaned_data["tool_request"]
        try:
            if request_pk:
                checkout = check_out_request(
                    request_pk, tool=form.cleaned_data["tool"], farmer=form.cleaned_data["farmer"],
                    due_back=form.cleaned_data["due_back"], condition_out=form.cleaned_data["condition_out"],
                )
            else:
                checkout = checkout_tool(
                    tool=form.cleaned_data["tool"], farmer=form.cleaned_data["farmer"],
                    due_back=form.cleaned_data["due_back"], condition_out=form.cleaned_data["condition_out"],
                )
        except ValidationError as exc:
            form.add_error(None, exc.messages)
        else:
            messages.success(
                request,
                f"{checkout.tool.name} checked out to {checkout.farmer}. Deposit ₹{checkout.deposit_collected:,.0f} collected.",
            )
            return redirect("tools:list")
    return render(request, "includes/edit_page.html", {
        "form": form, "heading": "Check out a tool",
        "introduction": introduction,
        "save_label": "Check out", "cancel_url": reverse("tools:list"),
        "unavailable": "" if Tool.objects.filter(status=Tool.Status.AVAILABLE).exists() else "No tools are available to check out right now.",
    })


def _return_page(request, checkout, form, preview=None, preview_error=""):
    return render(request, "tools/return.html", {
        "checkout": checkout, "form": form, "preview": preview, "preview_error": preview_error,
    })


def _open_checkout(pk):
    return get_object_or_404(
        ToolCheckout.objects.select_related("tool", "farmer"), pk=pk, returned_at__isnull=True,
    )


@staff_required
@require_http_methods(["GET", "POST"])
def tool_return(request, pk):
    checkout = get_object_or_404(ToolCheckout.objects.select_related("tool", "farmer"), pk=pk)
    if checkout.returned_at is not None:
        messages.info(request, f"{checkout.tool.name} was already returned.")
        return redirect("tools:list")
    if request.method == "POST":
        form = ToolReturnForm(request.POST)
        if form.is_valid():
            try:
                returned, bill = return_tool(
                    checkout=checkout,
                    condition_in=form.cleaned_data["condition_in"],
                    damage_deduction=form.cleaned_data["damage_deduction"] or 0,
                    returned_at=form.cleaned_data["returned_at"],
                    refund_amount=form.cleaned_data["refund_amount"] or 0,
                    refund_method=form.cleaned_data["refund_method"],
                    refund_reference=form.cleaned_data["refund_reference"],
                )
            except ValidationError as exc:
                form.add_error(None, exc.messages)
            else:
                if returned.damage_deduction > 0:
                    messages.warning(request, f"{returned.tool.name} returned damaged and sent to repair.")
                else:
                    messages.success(request, f"{returned.tool.name} returned by {returned.farmer}.")
                if returned.deposit_refunded > 0:
                    messages.success(request, f"Refund of ₹{returned.deposit_refunded:,.2f} recorded by {form.cleaned_data['refund_method']}.")
                return redirect("tools:list")
        return _return_page(request, checkout, form)

    form = ToolReturnForm()
    preview = preview_error = None
    try:
        preview = return_preview(checkout)
    except ValidationError as exc:
        preview_error = " ".join(exc.messages)
    return _return_page(request, checkout, form, preview, preview_error)


@staff_required
@require_GET
def tool_return_preview(request, pk):
    """HTMX fragment: late days, late fee, damage deduction and refund for the values typed so far."""
    checkout = _open_checkout(pk)
    form = ToolReturnForm(request.GET)
    preview = None
    error = ""
    if form.is_valid():
        try:
            preview = return_preview(
                checkout,
                returned_at=form.cleaned_data["returned_at"],
                condition_in=form.cleaned_data["condition_in"],
                damage_deduction=form.cleaned_data["damage_deduction"] or 0,
            )
        except ValidationError as exc:
            error = " ".join(exc.messages)
    else:
        error = "Enter the return date and time, and a valid damage amount."
    return render(request, "tools/return_preview.html", {"checkout": checkout, "preview": preview, "error": error})


@staff_required
@require_http_methods(["GET", "POST"])
def tool_refund(request, pk):
    checkout = get_object_or_404(
        ToolCheckout.objects.select_related("tool", "farmer"), pk=pk, returned_at__isnull=False,
    )
    remaining = checkout.deposit_refund_remaining
    if remaining <= 0:
        messages.info(request, "This deposit has already been settled.")
        return redirect("tools:list")
    form = ToolDepositRefundForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        try:
            refund = record_deposit_refund(checkout=checkout, **form.cleaned_data)
        except ValidationError as exc:
            form.add_error(None, exc.messages)
        else:
            messages.success(request, f"Refund of ₹{refund.amount:,.2f} recorded for {checkout.farmer}.")
            return redirect("tools:list")
    return render(request, "includes/edit_page.html", {
        "form": form, "heading": f"Refund {checkout.tool.name} deposit",
        "introduction": f"{checkout.farmer}: ₹{remaining:,.2f} remains to be refunded.",
        "save_label": "Record refund", "cancel_url": reverse("tools:list"),
    })


@staff_required
@require_POST
def tool_remind(request, pk):
    checkout = get_object_or_404(ToolCheckout.objects.select_related("tool", "farmer"), pk=pk)
    result = send_overdue_tool_reminder(checkout.pk)
    if result == "invalid":
        messages.error(request, f"No reminder sent: {checkout.tool.name} is not overdue or was already returned.")
    elif result == "recent":
        messages.info(request, f"A reminder for {checkout.tool.name} was already sent in the last {TOOL_REMINDER_PERIOD.days} days.")
    elif result == NotificationLog.Status.SENT:
        messages.success(request, f"Reminder sent to {checkout.farmer}.")
    else:
        messages.warning(request, f"Couldn't send the reminder to {checkout.farmer}. Check their Telegram link or phone number.")
    return redirect("tools:list")


@staff_required
@require_POST
def tool_request_cancel(request, pk):
    try:
        cancelled = staff_cancel_request(pk)
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
    else:
        messages.success(request, f"TR-{cancelled.pk} cancelled. {cancelled.farmer} has been told.")
    return redirect("tools:list")


@staff_required
@require_POST
def tool_repaired(request, pk):
    with transaction.atomic():
        tool = get_object_or_404(Tool.objects.select_for_update(), pk=pk)
        if tool.status == Tool.Status.REPAIR:
            tool.status = Tool.Status.AVAILABLE
            tool.save(update_fields=["status"])
            messages.success(request, f"{tool.name} is back in stock.")
        else:
            messages.info(request, f"{tool.name} is not waiting for repair.")
    return redirect("tools:list")
