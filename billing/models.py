"""Farm machinery hire is GST-exempt, so hire bills carry no GST."""

from decimal import Decimal, ROUND_HALF_UP

from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import connections, models, router, transaction


class Bill(models.Model):
    class Status(models.TextChoices):
        DRAFT = "DRAFT", "Draft"
        ISSUED = "ISSUED", "Issued"
        PARTLY_PAID = "PARTLY_PAID", "Partly paid"
        PAID = "PAID", "Paid"
        CANCELLED = "CANCELLED", "Cancelled"

    farmer = models.ForeignKey("core.Farmer", on_delete=models.PROTECT)
    number = models.CharField(max_length=30, unique=True, blank=True)
    issued_on = models.DateField()
    due_date = models.DateField()
    pay_after_mandi = models.BooleanField(default=False)
    status = models.CharField(max_length=11, choices=Status, default=Status.DRAFT)
    # The farmer's "Nahi" stays on the job as the operator logged it; how the office settled it lives here.
    dispute_resolved_at = models.DateTimeField(null=True, blank=True)
    dispute_note = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-issued_on", "-pk")

    def __str__(self):
        return self.number or "New bill"

    @property
    def total(self):
        if self.pk is None:
            return Decimal("0.00")
        return self.lines.aggregate(total=models.Sum("amount", default=Decimal("0.00")))["total"]

    @property
    def amount_paid(self):
        if self.pk is None:
            return Decimal("0.00")
        return self.payments.aggregate(total=models.Sum("amount", default=Decimal("0.00")))["total"]

    @property
    def balance(self):
        return self.total - self.amount_paid

    def save(self, *, force_insert=False, force_update=False, using=None, update_fields=None):
        if self.number or (update_fields is not None and "number" not in update_fields):
            return super().save(
                force_insert=force_insert, force_update=force_update, using=using, update_fields=update_fields,
            )

        using = using or router.db_for_write(type(self), instance=self)
        year = self.issued_on.year
        prefix = f"KS-{year:04d}-"
        with transaction.atomic(using=using):
            # Serialize number allocation within each issue year, even for the first bill.
            with connections[using].cursor() as cursor:
                cursor.execute("SELECT pg_advisory_xact_lock(hashtext('khetsaathi.bill.number'), %s)", [year])
            last_number = (
                type(self).objects.using(using)
                .filter(number__regex=rf"^{prefix}[0-9]{{5}}$")
                .order_by("-number")
                .values_list("number", flat=True)
                .first()
            )
            sequence = int(last_number.removeprefix(prefix)) + 1 if last_number else 1
            if sequence > 99999:
                raise ValueError(f"Bill numbers for {year} are exhausted.")

            self.number = f"{prefix}{sequence:05d}"
            try:
                return super().save(
                    force_insert=force_insert, force_update=force_update, using=using, update_fields=update_fields,
                )
            except Exception:
                self.number = ""
                raise


class BillLine(models.Model):
    class Unit(models.TextChoices):
        HOUR = "HOUR", "Hour"
        ACRE = "ACRE", "Acre"
        DAY = "DAY", "Day"
        FLAT = "FLAT", "Flat"

    bill = models.ForeignKey(Bill, on_delete=models.CASCADE, related_name="lines")
    job = models.ForeignKey("operations.Job", on_delete=models.PROTECT, null=True, blank=True)
    tool_checkout = models.ForeignKey(
        "operations.ToolCheckout", on_delete=models.PROTECT, null=True, blank=True,
    )
    description = models.CharField(max_length=255)
    quantity = models.DecimalField(max_digits=8, decimal_places=2, validators=[MinValueValidator(0)])
    unit = models.CharField(max_length=4, choices=Unit)
    rate = models.DecimalField(max_digits=10, decimal_places=2, validators=[MinValueValidator(0)])
    amount = models.DecimalField(
        max_digits=10, decimal_places=2, editable=False, validators=[MinValueValidator(0)],
    )

    class Meta:
        ordering = ("pk",)

    def __str__(self):
        return self.description

    def save(self, *, force_insert=False, force_update=False, using=None, update_fields=None):
        if update_fields is None or {"quantity", "rate", "amount"}.intersection(update_fields):
            self.amount = (Decimal(self.quantity) * Decimal(self.rate)).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP,
            )
            if update_fields is not None:
                update_fields = set(update_fields) | {"amount"}
        super().save(
            force_insert=force_insert, force_update=force_update, using=using, update_fields=update_fields,
        )


class Payment(models.Model):
    class Method(models.TextChoices):
        CASH = "CASH", "Cash"
        UPI = "UPI", "UPI"
        OTHER = "OTHER", "Other"

    bill = models.ForeignKey(Bill, on_delete=models.PROTECT, related_name="payments")
    amount = models.DecimalField(max_digits=10, decimal_places=2, validators=[MinValueValidator(0)])
    method = models.CharField(max_length=5, choices=Method)
    paid_at = models.DateTimeField()
    reference = models.CharField(max_length=120, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-paid_at", "-pk")

    def __str__(self):
        return f"Payment {self.pk or '(new)'}"


class ToolDepositRefund(models.Model):
    class Method(models.TextChoices):
        CASH = "CASH", "Cash"
        UPI = "UPI", "UPI"
        OTHER = "OTHER", "Other"

    checkout = models.ForeignKey(
        "operations.ToolCheckout", on_delete=models.PROTECT, related_name="deposit_refunds",
    )
    amount = models.DecimalField(max_digits=10, decimal_places=2, validators=[MinValueValidator(0.01)])
    method = models.CharField(max_length=5, choices=Method)
    refunded_at = models.DateTimeField()
    reference = models.CharField(max_length=120, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-refunded_at", "-pk")

    def __str__(self):
        return f"Tool deposit refund {self.pk or '(new)'}"


class Loan(models.Model):
    machine = models.ForeignKey("core.Machine", on_delete=models.PROTECT)
    lender = models.CharField(max_length=150)
    principal = models.DecimalField(max_digits=10, decimal_places=2, validators=[MinValueValidator(0)])
    emi_amount = models.DecimalField(max_digits=10, decimal_places=2, validators=[MinValueValidator(0)])
    emi_day_of_month = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(28)],
    )
    start_date = models.DateField()
    tenure_months = models.PositiveIntegerField(validators=[MinValueValidator(0)])

    class Meta:
        ordering = ("-start_date", "-pk")

    def __str__(self):
        return f"{self.lender} loan {self.pk or '(new)'}"


class LoanPayment(models.Model):
    loan = models.ForeignKey(Loan, on_delete=models.PROTECT)
    paid_on = models.DateField()
    amount = models.DecimalField(max_digits=10, decimal_places=2, validators=[MinValueValidator(0)])

    class Meta:
        ordering = ("-paid_on", "-pk")

    def __str__(self):
        return f"Loan payment {self.pk or '(new)'}"


class SubsidyClaim(models.Model):
    class Status(models.TextChoices):
        DRAFT = "DRAFT", "Draft"
        SUBMITTED = "SUBMITTED", "Submitted"
        APPROVED = "APPROVED", "Approved"
        RECEIVED = "RECEIVED", "Received"
        REJECTED = "REJECTED", "Rejected"

    machine = models.ForeignKey("core.Machine", on_delete=models.PROTECT)
    scheme = models.CharField(max_length=120, default="SMAM 40%")
    percent = models.DecimalField(
        max_digits=5, decimal_places=2, default=Decimal("40"), validators=[MinValueValidator(0)],
    )
    amount_claimed = models.DecimalField(max_digits=10, decimal_places=2, validators=[MinValueValidator(0)])
    status = models.CharField(max_length=9, choices=Status, default=Status.DRAFT)
    submitted_on = models.DateField(null=True, blank=True)
    received_on = models.DateField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-created_at", "-pk")

    def __str__(self):
        return f"{self.scheme} claim {self.pk or '(new)'}"
