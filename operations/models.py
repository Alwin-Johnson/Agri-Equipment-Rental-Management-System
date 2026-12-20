from datetime import timedelta
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models import Q
from django.utils import timezone


class Job(models.Model):
    class FarmerConfirmation(models.TextChoices):
        PENDING = "PENDING", "Pending"
        CONFIRMED = "CONFIRMED", "Confirmed"
        DISPUTED = "DISPUTED", "Disputed"

    class ConfirmedVia(models.TextChoices):
        TELEGRAM = "TELEGRAM", "Telegram"
        OPERATOR_PHONE = "OPERATOR_PHONE", "Operator's phone"
        OFFICE = "OFFICE", "Office"

    assignment = models.OneToOneField("bookings.Assignment", on_delete=models.PROTECT)
    started_at = models.DateTimeField(null=True, blank=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    start_hour_meter = models.DecimalField(
        max_digits=8, decimal_places=2, null=True, blank=True, validators=[MinValueValidator(0)],
    )
    end_hour_meter = models.DecimalField(
        max_digits=8, decimal_places=2, null=True, blank=True, validators=[MinValueValidator(0)],
    )
    start_photo = models.ImageField(upload_to="jobs/%Y/%m/", blank=True)
    end_photo = models.ImageField(upload_to="jobs/%Y/%m/", blank=True)
    field_photo = models.ImageField(upload_to="jobs/%Y/%m/", blank=True)
    acres_covered = models.DecimalField(
        max_digits=8, decimal_places=2, null=True, blank=True, validators=[MinValueValidator(0)],
    )
    lat = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    lng = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    farmer_confirmation = models.CharField(
        max_length=9, choices=FarmerConfirmation, default=FarmerConfirmation.PENDING,
    )
    confirmed_at = models.DateTimeField(null=True, blank=True)
    confirmed_via = models.CharField(max_length=16, choices=ConfirmedVia, blank=True)
    farmer_signature = models.ImageField(upload_to="jobs/signatures/%Y/%m/", blank=True)
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-created_at", "-pk")

    def __str__(self):
        return f"Job {self.pk or '(new)'}"

    @property
    def hours_worked(self):
        if self.start_hour_meter is None or self.end_hour_meter is None:
            return None
        return self.end_hour_meter - self.start_hour_meter

    def clean(self):
        super().clean()
        errors = {}
        readings = (self.start_hour_meter, self.end_hour_meter)
        if all(isinstance(reading, (Decimal, int)) for reading in readings) and self.hours_worked < 0:
            errors["end_hour_meter"] = "The ending meter reading must be at least the starting reading."
        if self.started_at and self.ended_at and self.ended_at < self.started_at:
            errors["ended_at"] = "The end time must be on or after the start time."
        if errors:
            raise ValidationError(errors)


class DieselFill(models.Model):
    machine = models.ForeignKey("core.Machine", on_delete=models.PROTECT)
    job = models.ForeignKey(Job, on_delete=models.PROTECT, null=True, blank=True)
    litres = models.DecimalField(max_digits=8, decimal_places=2, validators=[MinValueValidator(0)])
    cost = models.DecimalField(max_digits=10, decimal_places=2, validators=[MinValueValidator(0)])
    filled_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-filled_at", "-pk")

    def __str__(self):
        return f"Diesel fill {self.pk or '(new)'}"


class ServiceLog(models.Model):
    machine = models.ForeignKey("core.Machine", on_delete=models.PROTECT)
    done_on = models.DateField()
    engine_hours_at_service = models.DecimalField(
        max_digits=8, decimal_places=2, validators=[MinValueValidator(0)],
    )
    cost = models.DecimalField(max_digits=10, decimal_places=2, validators=[MinValueValidator(0)])
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ("-done_on", "-pk")

    def __str__(self):
        return f"Service log {self.pk or '(new)'}"


class Breakdown(models.Model):
    machine = models.ForeignKey("core.Machine", on_delete=models.PROTECT)
    reported_by = models.ForeignKey("core.Operator", on_delete=models.PROTECT, null=True, blank=True)
    reported_at = models.DateTimeField(default=timezone.now)
    description = models.TextField()
    resolved_at = models.DateTimeField(null=True, blank=True)
    acknowledged_by = models.ForeignKey(
        "core.Mechanic", on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
        help_text="The first mechanic to tap On my way.",
    )
    acknowledged_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-reported_at", "-pk")

    def __str__(self):
        return f"Breakdown {self.pk or '(new)'}"

    def mechanic_status_label(self) -> str:
        """What the office sees about the mechanic alert for this breakdown."""
        from django.utils import timezone

        from notifications.models import NotificationLog

        def clock(moment):
            return timezone.localtime(moment).strftime("%H:%M")

        if self.acknowledged_by_id:
            return f"Acknowledged by {self.acknowledged_by.name} {clock(self.acknowledged_at)}"
        logs = NotificationLog.objects.filter(template_key__startswith=f"breakdown_mechanic:{self.pk}:")
        sent = logs.filter(status=NotificationLog.Status.SENT).order_by("sent_at").first()
        if sent is not None:
            return f"Mechanic alerted {clock(sent.sent_at)}"
        if logs.exclude(status=NotificationLog.Status.SENT).exists():
            return "Mechanic alert failed"
        return "No mechanic linked"


class SparePart(models.Model):
    name = models.CharField(max_length=120, unique=True)
    stock_qty = models.PositiveIntegerField(validators=[MinValueValidator(0)])
    min_qty = models.PositiveIntegerField(validators=[MinValueValidator(0)])

    class Meta:
        ordering = ("name",)

    def __str__(self):
        return self.name

    @property
    def is_low(self):
        return self.stock_qty < self.min_qty


class SparePartUsage(models.Model):
    """One line of spare parts fitted during a service or a breakdown repair. Stock is deducted with it."""

    spare_part = models.ForeignKey(SparePart, on_delete=models.PROTECT, related_name="usages")
    machine = models.ForeignKey("core.Machine", on_delete=models.PROTECT)
    quantity = models.PositiveIntegerField(validators=[MinValueValidator(1)])
    service_log = models.ForeignKey(ServiceLog, on_delete=models.PROTECT, null=True, blank=True)
    breakdown = models.ForeignKey(Breakdown, on_delete=models.PROTECT, null=True, blank=True)
    used_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ("-used_at", "-pk")
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(service_log__isnull=False, breakdown__isnull=True)
                    | Q(service_log__isnull=True, breakdown__isnull=False)
                ),
                name="spare_usage_one_source",
            ),
        ]

    def __str__(self):
        return f"Spare part usage {self.pk or '(new)'}"


class Tool(models.Model):
    class Kind(models.TextChoices):
        SPRAYER = "SPRAYER", "Sprayer"
        PUMP = "PUMP", "Pump"
        OTHER = "OTHER", "Other"

    class Status(models.TextChoices):
        AVAILABLE = "AVAILABLE", "Available"
        CHECKED_OUT = "CHECKED_OUT", "Checked out"
        REPAIR = "REPAIR", "Repair"

    name = models.CharField(max_length=120)
    kind = models.CharField(max_length=7, choices=Kind)
    daily_rate = models.DecimalField(
        max_digits=10, decimal_places=2, default=Decimal("300"), validators=[MinValueValidator(0)],
    )
    deposit = models.DecimalField(
        max_digits=10, decimal_places=2, default=Decimal("1000"), validators=[MinValueValidator(0)],
    )
    status = models.CharField(max_length=11, choices=Status, default=Status.AVAILABLE)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("name", "pk")

    def __str__(self):
        return self.name


class ToolCheckout(models.Model):
    tool = models.ForeignKey(Tool, on_delete=models.PROTECT)
    farmer = models.ForeignKey("core.Farmer", on_delete=models.PROTECT)
    checked_out_at = models.DateTimeField()
    due_back = models.DateField()
    daily_rate_at_checkout = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True, validators=[MinValueValidator(0)],
    )
    returned_at = models.DateTimeField(null=True, blank=True)
    condition_out = models.TextField(blank=True)
    condition_in = models.TextField(blank=True)
    deposit_collected = models.DecimalField(
        max_digits=10, decimal_places=2, validators=[MinValueValidator(0)],
    )
    late_fee = models.DecimalField(
        max_digits=10, decimal_places=2, default=Decimal("0"), validators=[MinValueValidator(0)],
    )
    damage_deduction = models.DecimalField(
        max_digits=10, decimal_places=2, default=Decimal("0"), validators=[MinValueValidator(0)],
    )
    deposit_refunded = models.DecimalField(
        max_digits=10, decimal_places=2, default=Decimal("0"), validators=[MinValueValidator(0)],
    )

    class Meta:
        ordering = ("-checked_out_at", "-pk")

    def __str__(self):
        return f"Tool checkout {self.pk or '(new)'}"

    @property
    def is_overdue(self):
        return self.returned_at is None and self.due_back is not None and self.due_back < timezone.localdate()

    @property
    def deposit_refund_remaining(self):
        return max(Decimal("0"), self.deposit_collected - self.damage_deduction - self.deposit_refunded)


class ToolRequest(models.Model):
    """A farmer's request, made in the bot, for a tool of one kind from a start date for some days.

    Staff hand the tool over at the office through the normal check-out form; that links the
    request to the checkout and marks it CHECKED_OUT.
    """

    class Status(models.TextChoices):
        REQUESTED = "REQUESTED", "Requested"
        CHECKED_OUT = "CHECKED_OUT", "Checked out"
        CANCELLED = "CANCELLED", "Cancelled"

    MAX_DAYS = 14

    farmer = models.ForeignKey("core.Farmer", on_delete=models.PROTECT, related_name="tool_requests")
    kind = models.CharField(max_length=7, choices=Tool.Kind)
    start_date = models.DateField()
    days = models.PositiveSmallIntegerField()
    status = models.CharField(max_length=11, choices=Status, default=Status.REQUESTED)
    checkout = models.OneToOneField(
        ToolCheckout, on_delete=models.SET_NULL, null=True, blank=True, related_name="request",
    )
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("created_at", "pk")
        constraints = [
            models.UniqueConstraint(
                fields=("farmer", "kind"),
                condition=Q(status="REQUESTED"),
                name="one_open_tool_request_per_farmer_kind",
            ),
            models.CheckConstraint(
                condition=Q(days__gte=1, days__lte=14),
                name="tool_request_days_1_to_14",
            ),
        ]

    def __str__(self):
        return f"Tool request TR-{self.pk or '(new)'}"

    @property
    def due_back(self):
        """The last day of the rental: a 1-day rental is due back on its start day."""
        return self.start_date + timedelta(days=self.days - 1)
