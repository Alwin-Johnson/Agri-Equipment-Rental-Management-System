"""Check-out, return and billing of small rental tools."""

from datetime import timedelta
from functools import partial
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from billing.models import Bill, BillLine, Payment, ToolDepositRefund
from billing.delivery import schedule_bill_delivery
from billing.services import BILL_DUE_DAYS
from core.models import Farmer
from notifications import farmer_updates
from notifications.service import notify
from .models import Tool, ToolCheckout

CENT = Decimal("0.01")


def _money(value) -> Decimal:
    return (value if isinstance(value, Decimal) else Decimal(str(value))).quantize(
        CENT, rounding=ROUND_HALF_UP
    )


def available_tools():
    """Tools currently available for checkout."""
    return Tool.objects.filter(status=Tool.Status.AVAILABLE).order_by("name", "pk")


def active_checkouts():
    """Tool checkouts that have not been returned yet."""
    return (
        ToolCheckout.objects.filter(returned_at__isnull=True)
        .select_related("tool", "farmer")
        .order_by("due_back", "pk")
    )


def overdue_checkouts():
    """Active checkouts whose due-back date has passed."""
    return active_checkouts().filter(due_back__lt=timezone.localdate())


def checkout_tool(
    *, tool: Tool, farmer: Farmer, due_back, condition_out="", checked_out_at=None,
    expected_rate=None, expected_deposit=None,
) -> ToolCheckout:
    """Check out a tool and capture the configured deposit in one transaction."""
    with transaction.atomic():
        # Lock checkouts before the tool, matching return_tool's lock order.
        active = list(
            ToolCheckout.objects.select_for_update().filter(
                tool_id=tool.pk, returned_at__isnull=True
            )
        )
        if active:
            raise ValidationError("This tool is already checked out.")
        locked_tool = Tool.objects.select_for_update().get(pk=tool.pk)
        if locked_tool.status != Tool.Status.AVAILABLE:
            raise ValidationError("This tool is not available for checkout.")
        if (expected_rate is not None and locked_tool.daily_rate != expected_rate
                or expected_deposit is not None and locked_tool.deposit != expected_deposit):
            raise ValidationError("The rate or deposit changed. Please review the tool again.")

        checked_at = checked_out_at or timezone.now()
        if due_back < timezone.localdate(checked_at):
            raise ValidationError("Due back date must be on or after the checkout date.")

        checkout = ToolCheckout(
            tool=locked_tool,
            farmer=farmer,
            checked_out_at=checked_at,
            due_back=due_back,
            daily_rate_at_checkout=locked_tool.daily_rate,
            condition_out=condition_out,
            deposit_collected=locked_tool.deposit,
        )
        checkout.full_clean()
        checkout.save()

        locked_tool.status = Tool.Status.CHECKED_OUT
        locked_tool.save(update_fields=["status"])
        transaction.on_commit(partial(
            notify, farmer=farmer, template_key=f"tool_checkout:{checkout.pk}:handed_over",
            text=farmer_updates.tool_handed_over(checkout),
        ))

    return checkout


def return_preview(
    checkout: ToolCheckout, *, returned_at=None, condition_in="", damage_deduction=0
) -> dict:
    """Calculate rental, late fees and the refund without writing to the database."""
    tz = timezone.get_default_timezone()
    effective_returned_at = returned_at or timezone.now()
    if timezone.is_naive(effective_returned_at) or effective_returned_at < checkout.checked_out_at:
        raise ValidationError("Return time must be on or after the checkout time.")
    if effective_returned_at > timezone.now() + timedelta(minutes=5):
        raise ValidationError("Return time cannot be in the future.")
    return_day = timezone.localdate(effective_returned_at, tz)
    checkout_day = timezone.localtime(checkout.checked_out_at, tz).date()
    rental_days = max(1, (return_day - checkout_day).days + 1)
    overdue_days = max(0, (return_day - checkout.due_back).days)

    try:
        raw_damage = (
            damage_deduction
            if isinstance(damage_deduction, Decimal)
            else Decimal(str(damage_deduction))
        )
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValidationError("Enter a valid damage deduction.") from exc
    if not raw_damage.is_finite() or raw_damage < 0:
        raise ValidationError("Enter a valid damage deduction.")

    deposit_collected = _money(checkout.deposit_collected)
    damage = _money(min(max(raw_damage, Decimal("0")), deposit_collected))
    daily_rate = checkout.daily_rate_at_checkout if checkout.daily_rate_at_checkout is not None else checkout.tool.daily_rate
    rental_amount = _money(Decimal(rental_days) * daily_rate)
    late_amount = _money(Decimal(overdue_days) * daily_rate)
    refundable = _money(max(Decimal("0"), deposit_collected - damage))

    return {
        "rental_days": rental_days,
        "daily_rate": daily_rate,
        "overdue_days": overdue_days,
        "rental_amount": rental_amount,
        "late_amount": late_amount,
        "damage_deduction": damage,
        "deposit_collected": deposit_collected,
        "refundable": refundable,
        "outstanding": _money(rental_amount + late_amount),
        "tool": checkout.tool,
        "farmer": checkout.farmer,
        "condition_in": condition_in,
        "returned_at": effective_returned_at,
    }


def create_bill_for_tool_checkout(
    checkout: ToolCheckout, *, preview: dict | None = None
) -> Bill | None:
    """Create (or reuse) the issued bill for a returned tool checkout."""
    existing_line = BillLine.objects.select_related("bill").filter(
        tool_checkout=checkout
    ).first()
    if existing_line is not None:
        return existing_line.bill

    if preview is None:
        preview = return_preview(checkout, returned_at=checkout.returned_at)
    tool = checkout.tool
    tz = timezone.get_default_timezone()
    issued_on = timezone.localdate(preview["returned_at"], tz)
    bill = Bill.objects.create(
        farmer=checkout.farmer,
        issued_on=issued_on,
        due_date=issued_on + timedelta(days=BILL_DUE_DAYS),
        status=Bill.Status.ISSUED,
    )
    BillLine.objects.create(
        bill=bill,
        tool_checkout=checkout,
        description=f"{tool.name} rental",
        quantity=Decimal(preview["rental_days"]),
        unit=BillLine.Unit.DAY,
        rate=preview["daily_rate"],
    )
    if preview["late_amount"] > 0:
        BillLine.objects.create(
            bill=bill,
            tool_checkout=checkout,
            description="Late return charge",
            quantity=Decimal("1"),
            unit=BillLine.Unit.FLAT,
            rate=preview["late_amount"],
        )
    if preview["damage_deduction"] > 0:
        # The damage is kept out of the deposit refund, so it is real business
        # income. Record it as a paid flat line (settled by the withheld deposit)
        # rather than adding it to the amount still owed by the farmer.
        BillLine.objects.create(
            bill=bill,
            tool_checkout=checkout,
            description="Damage charge (withheld from deposit)",
            quantity=Decimal("1"),
            unit=BillLine.Unit.FLAT,
            rate=preview["damage_deduction"],
        )
        Payment.objects.create(
            bill=bill,
            amount=preview["damage_deduction"],
            method=Payment.Method.CASH,
            paid_at=preview["returned_at"],
            reference=f"Withheld from tool deposit #{checkout.pk}",
        )
    schedule_bill_delivery(bill)
    return bill


def return_tool(
    *, checkout: ToolCheckout, condition_in="", damage_deduction=0, returned_at=None,
    refund_amount=0, refund_method="", refund_reference="",
) -> tuple[ToolCheckout, Bill | None]:
    """Return a tool, settle its deposit and issue (or reuse) its bill."""
    with transaction.atomic():
        locked_checkout = (
            ToolCheckout.objects.select_for_update()
            .select_related("tool", "farmer")
            .get(pk=checkout.pk)
        )
        if locked_checkout.returned_at is not None:
            raise ValidationError("This tool has already been returned.")
        locked_tool = Tool.objects.select_for_update().get(pk=locked_checkout.tool_id)

        preview = return_preview(
            locked_checkout,
            returned_at=returned_at,
            condition_in=condition_in,
            damage_deduction=damage_deduction,
        )
        try:
            actual_refund = _money(refund_amount)
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise ValidationError("Enter a valid refund amount.") from exc
        if not actual_refund.is_finite() or actual_refund < 0 or actual_refund > preview["refundable"]:
            raise ValidationError("The refund cannot exceed the refundable deposit.")
        if actual_refund and refund_method not in ToolDepositRefund.Method.values:
            raise ValidationError("Choose a valid refund method.")

        locked_checkout.returned_at = preview["returned_at"]
        locked_checkout.condition_in = preview["condition_in"]
        locked_checkout.late_fee = preview["late_amount"]
        locked_checkout.damage_deduction = preview["damage_deduction"]
        locked_checkout.deposit_refunded = Decimal("0")
        locked_checkout.save(
            update_fields=[
                "returned_at", "condition_in", "late_fee", "damage_deduction", "deposit_refunded",
            ]
        )
        if actual_refund:
            record_deposit_refund(
                checkout=locked_checkout, amount=actual_refund,
                method=refund_method, reference=refund_reference,
            )
            locked_checkout.deposit_refunded = actual_refund

        locked_tool.status = (
            Tool.Status.REPAIR if preview["damage_deduction"] > 0 else Tool.Status.AVAILABLE
        )
        locked_tool.save(update_fields=["status"])

        bill = create_bill_for_tool_checkout(locked_checkout, preview=preview)

    return locked_checkout, bill


def record_deposit_refund(*, checkout: ToolCheckout, amount, method, reference="") -> ToolDepositRefund:
    """Record one cash movement against a returned checkout's remaining deposit."""
    with transaction.atomic():
        locked = ToolCheckout.objects.select_for_update().get(pk=checkout.pk)
        if locked.returned_at is None:
            raise ValidationError("Return the tool before recording a deposit refund.")
        try:
            amount = _money(amount)
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise ValidationError("Enter a valid refund amount.") from exc
        remaining = locked.deposit_collected - locked.damage_deduction - locked.deposit_refunded
        if not amount.is_finite() or amount <= 0 or amount > remaining:
            raise ValidationError("The refund must be positive and cannot exceed the remaining deposit.")
        if method not in ToolDepositRefund.Method.values:
            raise ValidationError("Choose a valid refund method.")
        refund = ToolDepositRefund.objects.create(
            checkout=locked, amount=amount, method=method,
            refunded_at=timezone.now(), reference=reference,
        )
        locked.deposit_refunded += amount
        locked.save(update_fields=["deposit_refunded"])
        transaction.on_commit(partial(
            notify, farmer=locked.farmer, template_key=f"tool_refund:{refund.pk}",
            text=farmer_updates.tool_deposit_refunded(refund, locked),
        ))
        return refund
