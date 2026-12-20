from datetime import datetime, time, timedelta
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils import timezone


class District(models.Model):
    name = models.CharField(max_length=120, unique=True)
    bigha_to_acre = models.DecimalField(
        max_digits=8, decimal_places=4, validators=[MinValueValidator(0)],
        help_text="Acres per bigha in this district.",
    )

    class Meta:
        ordering = ("name",)

    def __str__(self):
        return self.name


class Village(models.Model):
    name = models.CharField(max_length=120)
    district = models.ForeignKey(District, on_delete=models.PROTECT)
    lat = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    lng = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    voice_aliases = models.TextField(
        blank=True, help_text="Alternative village names and spellings used in voice bookings, one per line.",
    )

    class Meta:
        ordering = ("name", "district", "pk")
        constraints = [
            models.UniqueConstraint(fields=("name", "district"), name="unique_village_in_district"),
        ]

    def __str__(self):
        return f"{self.name}, {self.district}"


class Farmer(models.Model):
    class Language(models.TextChoices):
        HINDI = "hi", "Hindi"
        ENGLISH = "en", "English"

    name = models.CharField(max_length=150)
    phone = models.CharField(max_length=15, unique=True)
    village = models.ForeignKey(Village, on_delete=models.PROTECT)
    telegram_chat_id = models.BigIntegerField(null=True, blank=True, unique=True)
    preferred_language = models.CharField(max_length=2, choices=Language, default=Language.HINDI)
    is_sarpanch = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("name", "pk")

    def __str__(self):
        return self.name


class FarmField(models.Model):
    """A farmer's field, saved the first time it is booked so the farmer never has to repeat it.

    Booking.save() finds or creates it from the farmer, village and area as entered.
    """
    farmer = models.ForeignKey(Farmer, on_delete=models.CASCADE, related_name="fields")
    village = models.ForeignKey(Village, on_delete=models.PROTECT)
    area_value = models.DecimalField(max_digits=8, decimal_places=2, validators=[MinValueValidator(0)])
    area_unit = models.CharField(max_length=5, choices=(("BIGHA", "Bigha"), ("ACRE", "Acre")))
    area_acres = models.DecimalField(max_digits=8, decimal_places=2, validators=[MinValueValidator(0)])
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-pk",)
        constraints = [
            models.UniqueConstraint(fields=["farmer", "village", "area_value", "area_unit"], name="one_field_per_farmer_area"),
        ]

    def __str__(self):
        return f"{self.village} · {self.area_value.normalize():f} {self.get_area_unit_display().lower()}"


class MachineType(models.Model):
    class BillingUnit(models.TextChoices):
        HOUR = "HOUR", "per hour"
        ACRE = "ACRE", "per acre"
        DAY = "DAY", "per day"

    name = models.CharField(max_length=120)
    code = models.SlugField(unique=True)
    voice_aliases = models.TextField(
        blank=True, help_text="Equipment names and phrases farmers use in voice bookings, one per line.",
    )
    billing_unit = models.CharField(max_length=4, choices=BillingUnit)
    rate = models.DecimalField(max_digits=10, decimal_places=2, validators=[MinValueValidator(0)])
    needs_rain_to_open = models.BooleanField(
        default=False, help_text="Sowing machines wait for 100 mm of rain.",
    )
    service_interval_hours = models.DecimalField(
        max_digits=8, decimal_places=2, default=Decimal("250"), validators=[MinValueValidator(0)],
    )
    expected_litres_per_hour = models.DecimalField(
        max_digits=8, decimal_places=2, null=True, blank=True, validators=[MinValueValidator(0)],
        help_text="Diesel this type should use per engine hour. Blank turns the diesel-loss check off.",
    )
    follow_up_type = models.ForeignKey(
        "self", on_delete=models.SET_NULL, null=True, blank=True, related_name="offered_after",
        help_text="Offered to the farmer after a job of this type completes.",
    )
    requires_machine_type = models.ForeignKey(
        "self", on_delete=models.SET_NULL, null=True, blank=True, related_name="required_by_types",
        help_text="Companion machine type (e.g. a tractor) reserved alongside this equipment.",
    )

    class Meta:
        ordering = ("name", "pk")

    def clean(self):
        super().clean()
        if self.pk and self.requires_machine_type_id == self.pk:
            raise ValidationError({"requires_machine_type": "A machine type cannot require itself."})

    def __str__(self):
        return self.name


class TelegramBookingLimits(models.Model):
    max_area_acres = models.DecimalField(
        max_digits=8, decimal_places=2, default=Decimal("200"), validators=[MinValueValidator(Decimal("0.01"))],
    )
    max_advance_days = models.PositiveIntegerField(default=60, validators=[MaxValueValidator(3650)])
    max_range_days = models.PositiveIntegerField(default=14, validators=[MaxValueValidator(3650)])

    class Meta:
        verbose_name_plural = "Telegram booking limits"
        constraints = [models.CheckConstraint(condition=models.Q(id=1), name="one_telegram_booking_limits")]

    @classmethod
    def current(cls):
        return cls.objects.filter(pk=1).first() or cls(pk=1)

    def __str__(self):
        return "Telegram booking limits"


class Machine(models.Model):
    class Status(models.TextChoices):
        AVAILABLE = "AVAILABLE", "Available"
        IN_SERVICE = "IN_SERVICE", "In service"
        BROKEN = "BROKEN", "Broken"
        RETIRED = "RETIRED", "Retired"

    name = models.CharField(max_length=120)
    registration_no = models.CharField(max_length=30, blank=True)
    machine_type = models.ForeignKey(MachineType, on_delete=models.PROTECT)
    status = models.CharField(max_length=10, choices=Status, default=Status.AVAILABLE)
    engine_hours = models.DecimalField(
        max_digits=8, decimal_places=2, default=Decimal("0"), validators=[MinValueValidator(0)],
    )
    last_service_engine_hours = models.DecimalField(
        max_digits=8, decimal_places=2, default=Decimal("0"), validators=[MinValueValidator(0)],
    )
    base_village = models.ForeignKey(
        "Village", on_delete=models.PROTECT, null=True, blank=True, related_name="+",
        help_text="Where the machine is kept overnight; travel to the first job of the day starts here.",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("name", "pk")

    def __str__(self):
        return self.name

    @property
    def service_due_in_hours(self):
        return self.machine_type.service_interval_hours - (self.engine_hours - self.last_service_engine_hours)

    @property
    def is_service_overdue(self):
        return self.service_due_in_hours <= 0


class Operator(models.Model):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
    )
    name = models.CharField(max_length=150)
    phone = models.CharField(max_length=15, unique=True)
    telegram_chat_id = models.BigIntegerField(null=True, blank=True, unique=True)
    hourly_pay = models.DecimalField(max_digits=10, decimal_places=2, validators=[MinValueValidator(0)])
    is_active = models.BooleanField(default=True)
    can_operate = models.ManyToManyField(MachineType, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("name", "pk")

    def __str__(self):
        return self.name


class Mechanic(models.Model):
    """A workshop mechanic who gets breakdown alerts on Telegram and can acknowledge them."""

    name = models.CharField(max_length=150)
    phone = models.CharField(max_length=15, unique=True)
    telegram_chat_id = models.BigIntegerField(null=True, blank=True, unique=True)
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        help_text="Optional login in the Mechanic group.",
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("name", "pk")

    def __str__(self):
        return self.name

    @property
    def telegram_linked(self) -> bool:
        return self.telegram_chat_id is not None


class OperatorUnavailability(models.Model):
    """Dated leave or unavailability window for an operator (inclusive of start_date and end_date)."""

    operator = models.ForeignKey(Operator, on_delete=models.CASCADE, related_name="unavailabilities")
    start_date = models.DateField()
    end_date = models.DateField()
    reason = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("start_date", "end_date", "pk")
        verbose_name_plural = "operator unavailabilities"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(end_date__gte=models.F("start_date")),
                name="operator_unavailability_end_gte_start",
            ),
        ]

    def clean(self):
        super().clean()
        if self.start_date and self.end_date and self.end_date < self.start_date:
            raise ValidationError({"end_date": "End date must be on or after the start date."})
        if self.operator_id and self.start_date and self.end_date and self.end_date >= self.start_date:
            from django.db.backends.postgresql.psycopg_any import DateTimeTZRange

            from bookings.models import Assignment

            tz = timezone.get_default_timezone()
            start = datetime.combine(self.start_date, time.min, tzinfo=tz)
            end = datetime.combine(self.end_date + timedelta(days=1), time.min, tzinfo=tz)
            if Assignment.objects.filter(
                operator_id=self.operator_id, is_active=True,
                slot__overlap=DateTimeTZRange(start, end),
            ).exists():
                raise ValidationError({
                    "start_date": "This operator already has an assignment during these dates. Re-plan it before recording leave."
                })

    def __str__(self):
        if self.start_date == self.end_date:
            return f"{self.operator} unavailable on {self.start_date}"
        return f"{self.operator} unavailable {self.start_date} to {self.end_date}"
