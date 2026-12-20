"""Farmer tool requests: what can be rented, requesting, cancelling, and handing a request over.

Requests never create a checkout on their own. Staff hand the tool over at the office through the
normal check-out form (`check_out_request`), which reuses `checkout_tool` and its deposit logic.
Farmer messages are sent after commit, one per event.
"""

from collections import Counter
from dataclasses import dataclass
from datetime import timedelta
from functools import partial

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from notifications import farmer_updates
from notifications.service import notify
from .models import Tool, ToolCheckout, ToolRequest
from .tool_services import checkout_tool, return_preview

MAX_START_AHEAD_DAYS = 7
DAY_CHOICES = (1, 2, 3, 5, 7)  # the buttons the bot offers; the service accepts any 1..MAX_DAYS
OPEN_REQUEST_MESSAGE = "You already have an open request for this kind of tool. Cancel it first to change it."


@dataclass(frozen=True)
class KindOffer:
    kind: str
    label: str
    daily_rate: object
    deposit: object
    total: int
    free_now: int


def _most_common(values):
    counts = Counter(values)
    # Most common value; on a tie the higher amount, so the figure shown is never the lower one by accident.
    return max(counts, key=lambda value: (counts[value], value))


def kinds_for_farmers(today=None) -> list[KindOffer]:
    """Each tool kind with at least one tool: its usual rate and deposit, and how many are free now.

    Free now = AVAILABLE tools minus open requests of that kind that start on or before today.
    """
    today = today or timezone.localdate()
    open_by_kind = Counter(
        ToolRequest.objects.filter(
            status=ToolRequest.Status.REQUESTED, start_date__lte=today,
        ).values_list("kind", flat=True)
    )
    offers = []
    for kind, label in Tool.Kind.choices:
        tools = list(Tool.objects.filter(kind=kind).order_by("name", "pk"))
        if not tools:
            continue
        available = sum(1 for tool in tools if tool.status == Tool.Status.AVAILABLE)
        offers.append(KindOffer(
            kind=kind,
            label=label,
            daily_rate=_most_common([tool.daily_rate for tool in tools]),
            deposit=_most_common([tool.deposit for tool in tools]),
            total=len(tools),
            free_now=max(0, available - open_by_kind.get(kind, 0)),
        ))
    return offers


def offer_for_kind(kind: str, today=None) -> KindOffer | None:
    return next((offer for offer in kinds_for_farmers(today) if offer.kind == kind), None)


def validate_request(kind, start_date, days, today=None) -> None:
    today = today or timezone.localdate()
    if kind not in Tool.Kind.values or not Tool.objects.filter(kind=kind).exists():
        raise ValidationError("Choose a tool that is available to rent.")
    if not isinstance(days, int) or not 1 <= days <= ToolRequest.MAX_DAYS:
        raise ValidationError(f"Choose between 1 and {ToolRequest.MAX_DAYS} days.")
    if not today <= start_date <= today + timedelta(days=MAX_START_AHEAD_DAYS):
        raise ValidationError(f"Choose a start date from today to {MAX_START_AHEAD_DAYS} days ahead.")


def _notify_later(farmer, template_key, text):
    transaction.on_commit(partial(notify, farmer=farmer, template_key=template_key, text=text))


def request_tool(farmer, kind, start_date, days) -> ToolRequest:
    """Save a REQUESTED request. Raises ValidationError with a message the farmer can read."""
    validate_request(kind, start_date, days)
    try:
        with transaction.atomic():
            if ToolRequest.objects.filter(
                farmer=farmer, kind=kind, status=ToolRequest.Status.REQUESTED,
            ).exists():
                raise ValidationError(OPEN_REQUEST_MESSAGE)
            request = ToolRequest.objects.create(
                farmer=farmer, kind=kind, start_date=start_date, days=days,
                status=ToolRequest.Status.REQUESTED,
            )
    except IntegrityError as exc:
        raise ValidationError(OPEN_REQUEST_MESSAGE) from exc
    offer = offer_for_kind(kind)
    if offer is not None:
        text = farmer_updates.tool_request_received(request, daily_rate=offer.daily_rate, deposit=offer.deposit)
        _notify_later(farmer, f"tool_request:{request.pk}:received", text)
    return request


def cancel_request(farmer, pk) -> ToolRequest:
    """A farmer cancels their own open request. Nothing is sent: they chose it."""
    with transaction.atomic():
        request = (
            ToolRequest.objects.select_for_update()
            .filter(pk=pk, farmer=farmer, status=ToolRequest.Status.REQUESTED)
            .first()
        )
        if request is None:
            raise ValidationError("This request cannot be cancelled.")
        request.status = ToolRequest.Status.CANCELLED
        request.save(update_fields=["status", "updated_at"])
    return request


def staff_cancel_request(pk) -> ToolRequest:
    """Staff cancel an open request and the farmer is told."""
    with transaction.atomic():
        request = (
            ToolRequest.objects.select_for_update().select_related("farmer")
            .filter(pk=pk, status=ToolRequest.Status.REQUESTED)
            .first()
        )
        if request is None:
            raise ValidationError("Only an open request can be cancelled.")
        request.status = ToolRequest.Status.CANCELLED
        request.save(update_fields=["status", "updated_at"])
        _notify_later(
            request.farmer,
            f"tool_request:{request.pk}:cancelled",
            farmer_updates.tool_request_cancelled(request),
        )
    return request


def open_requests():
    """Open requests for staff, oldest first."""
    return (
        ToolRequest.objects.filter(status=ToolRequest.Status.REQUESTED)
        .select_related("farmer", "farmer__village")
        .order_by("created_at", "pk")
    )


def open_request(pk) -> ToolRequest | None:
    return ToolRequest.objects.select_related("farmer").filter(pk=pk, status=ToolRequest.Status.REQUESTED).first()


def check_out_request(request_pk, *, tool: Tool, farmer, due_back, condition_out="") -> ToolCheckout:
    """Check out a tool for an open request: the normal check-out, then the request is linked to it."""
    with transaction.atomic():
        request = ToolRequest.objects.select_for_update().filter(pk=request_pk).first()
        if request is None or request.status != ToolRequest.Status.REQUESTED:
            raise ValidationError("This request is no longer open.")
        if request.farmer_id != farmer.pk:
            raise ValidationError("The farmer does not match this request.")
        if tool.kind != request.kind:
            raise ValidationError("Choose a tool of the kind the farmer asked for.")
        checkout = checkout_tool(
            tool=tool, farmer=farmer, due_back=due_back, condition_out=condition_out,
        )
        request.status = ToolRequest.Status.CHECKED_OUT
        request.checkout = checkout
        request.save(update_fields=["status", "checkout", "updated_at"])
    return checkout


def _late_figures(checkout, now):
    preview = return_preview(checkout, returned_at=now)
    return preview["overdue_days"], preview["late_amount"]


def farmer_tools(farmer, now=None) -> dict:
    """What the farmer has: open requests, and tools currently with them (days late and late fee so far)."""
    now = now or timezone.now()
    requests = list(
        ToolRequest.objects.filter(farmer=farmer, status=ToolRequest.Status.REQUESTED)
        .order_by("start_date", "pk")
    )
    checkouts = []
    active = (
        ToolCheckout.objects.filter(farmer=farmer, returned_at__isnull=True)
        .select_related("tool")
        .order_by("due_back", "pk")
    )
    for checkout in active:
        days_late, late_fee = _late_figures(checkout, now)
        checkouts.append({
            "checkout": checkout,
            "tool": checkout.tool,
            "due_back": checkout.due_back,
            "days_late": days_late,
            "late_fee": late_fee,
        })
    return {"requests": requests, "checkouts": checkouts}
