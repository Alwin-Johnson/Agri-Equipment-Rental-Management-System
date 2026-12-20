from decimal import Decimal, ROUND_HALF_UP

from django.conf import settings
from django.contrib.postgres.constraints import ExclusionConstraint
from django.contrib.postgres.fields import DateTimeRangeField, RangeOperators
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models, transaction
from django.db.models import F, Func, Q
from django.utils import timezone


class BookingGroup(models.Model):
    sarpanch = models.ForeignKey(
        "core.Farmer", on_delete=models.PROTECT, limit_choices_to={"is_sarpanch": True},
    )
    village = models.ForeignKey("core.Village", on_delete=models.PROTECT)
    name = models.CharField(max_length=120, blank=True)
    machine_type = models.ForeignKey(
        "core.MachineType", on_delete=models.PROTECT, null=True, blank=True,
        help_text="Default machine type for member bookings.",
    )
    agreed_rate = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True, validators=[MinValueValidator(0)],
    )
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-created_at", "-pk")

    def __str__(self):
        if self.name:
            return self.name
        if self.village_id:
            return f"{self.village} group"
        return f"Booking group {self.pk or '(new)'}"


# Common crops around Indore, offered as one-tap choices (English is stored, Hindi is shown to Hindi users).
# Any other crop can still be typed.
COMMON_CROPS = (
    ("Soybean", "सोयाबीन"), ("Wheat", "गेहूँ"), ("Gram", "चना"),
    ("Maize", "मक्का"), ("Garlic", "लहसुन"), ("Onion", "प्याज़"),
)


def crop_label(crop, hindi):
    """A stored crop in the farmer's language: the Hindi name for a common crop, else as typed."""
    return dict(COMMON_CROPS).get(crop, crop) if hindi else crop


class Booking(models.Model):
    class AreaUnit(models.TextChoices):
        ACRE = "ACRE", "Acre"
        BIGHA = "BIGHA", "Bigha"

    class Status(models.TextChoices):
        REQUESTED = "REQUESTED", "Requested"
        QUEUED = "QUEUED", "Queued"
        SCHEDULED = "SCHEDULED", "Scheduled"
        IN_PROGRESS = "IN_PROGRESS", "In progress"
        COMPLETED = "COMPLETED", "Completed"
        CANCELLED = "CANCELLED", "Cancelled"

    class Source(models.TextChoices):
        WALK_IN = "WALK_IN", "Walk-in"
        PHONE_CALL = "PHONE_CALL", "Phone call"
        MISSED_CALL = "MISSED_CALL", "Missed call"
        TELEGRAM_BUTTONS = "TELEGRAM_BUTTONS", "Telegram buttons"
        TELEGRAM_VOICE = "TELEGRAM_VOICE", "Telegram voice"

    farmer = models.ForeignKey("core.Farmer", on_delete=models.PROTECT)
    machine_type = models.ForeignKey("core.MachineType", on_delete=models.PROTECT)
    village = models.ForeignKey("core.Village", on_delete=models.PROTECT)
    field = models.ForeignKey("core.FarmField", on_delete=models.SET_NULL, null=True, blank=True, related_name="bookings")
    group = models.ForeignKey(BookingGroup, on_delete=models.PROTECT, null=True, blank=True)
    follow_up_of = models.ForeignKey(
        "self", on_delete=models.PROTECT, null=True, blank=True, related_name="follow_up_bookings",
        help_text="The completed booking whose job led to this follow-up offer (for example straw reaper after a combine).",
    )
    area_value = models.DecimalField(max_digits=8, decimal_places=2, validators=[MinValueValidator(0)])
    area_unit = models.CharField(max_length=5, choices=AreaUnit)
    area_acres = models.DecimalField(
        max_digits=8, decimal_places=2, editable=False, validators=[MinValueValidator(0)],
    )
    field_lat = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    field_lng = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    preferred_from = models.DateField()
    preferred_to = models.DateField()
    requires_rain = models.BooleanField(blank=True)
    status = models.CharField(max_length=11, choices=Status, default=Status.REQUESTED)
    source = models.CharField(max_length=16, choices=Source, default=Source.WALK_IN)
    raw_message = models.TextField(blank=True)
    crop = models.CharField(max_length=100, blank=True)
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("created_at", "pk")
        indexes = [models.Index(fields=("status", "created_at"), name="booking_status_created_idx")]
        constraints = [
            models.UniqueConstraint(
                fields=["follow_up_of"], condition=models.Q(follow_up_of__isnull=False), name="one_follow_up_per_booking",
            ),
        ]

    def __str__(self):
        return f"Booking {self.pk or '(new)'}"

    def clean(self):
        super().clean()
        errors = {}
        if self.preferred_from and self.preferred_to and self.preferred_to < self.preferred_from:
            errors["preferred_to"] = "The end date must be on or after the start date."
        if isinstance(self.area_value, (Decimal, int)) and self.area_value <= 0:
            errors["area_value"] = "The area must be greater than zero."
        if errors:
            raise ValidationError(errors)

    @staticmethod
    def calculate_acres(area_value, area_unit, village):
        acres = Decimal(area_value)
        if area_unit == Booking.AreaUnit.BIGHA:
            acres *= village.district.bigha_to_acre
        return acres.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    def save(self, *, force_insert=False, force_update=False, using=None, update_fields=None):
        if self._state.adding and self.requires_rain is None:
            self.requires_rain = self.machine_type.needs_rain_to_open

        area_fields = {"area_value", "area_unit", "village", "village_id", "area_acres"}
        if update_fields is None or area_fields.intersection(update_fields):
            self.area_acres = self.calculate_acres(self.area_value, self.area_unit, self.village)
            self.field = self.remember_field()
            if update_fields is not None:
                update_fields = set(update_fields) | {"area_acres", "field"}

        super().save(
            force_insert=force_insert, force_update=force_update, using=using, update_fields=update_fields,
        )

    def remember_field(self):
        """The farmer's saved field for this village and area, created on first use."""
        from core.models import FarmField

        field, _ = FarmField.objects.get_or_create(
            farmer_id=self.farmer_id, village_id=self.village_id, area_value=self.area_value, area_unit=self.area_unit,
            defaults={"area_acres": self.area_acres},
        )
        return field

    @property
    def active_assignment(self):
        return self.assignments.filter(is_active=True).first()


class Assignment(models.Model):
    booking = models.ForeignKey(Booking, on_delete=models.PROTECT, related_name="assignments")
    machine = models.ForeignKey("core.Machine", on_delete=models.PROTECT)
    companion_machine = models.ForeignKey(
        "core.Machine", on_delete=models.PROTECT, null=True, blank=True, related_name="companion_assignments",
    )
    operator = models.ForeignKey("core.Operator", on_delete=models.PROTECT)
    slot = DateTimeRangeField()
    travel_minutes = models.PositiveIntegerField(default=0, validators=[MinValueValidator(0)])
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("slot", "pk")
        constraints = [
            models.UniqueConstraint(
                fields=["booking"], condition=models.Q(is_active=True),
                name="one_active_assignment_per_booking",
            ),
            # A machine is busy from travel_minutes before the slot starts (see bookings.travel.occupancy), so the
            # constraint uses the immutable SQL function ks_machine_occupancy (migration 0005). Operators are busy
            # for the slot only.
            ExclusionConstraint(
                name="no_machine_double_booking",
                expressions=[
                    ("machine", RangeOperators.EQUAL),
                    (
                        Func(F("slot"), F("travel_minutes"), function="ks_machine_occupancy", output_field=DateTimeRangeField()),
                        RangeOperators.OVERLAPS,
                    ),
                ],
                condition=models.Q(is_active=True),
                index_type="gist",
            ),
            ExclusionConstraint(
                name="no_operator_double_booking",
                expressions=[("operator", RangeOperators.EQUAL), ("slot", RangeOperators.OVERLAPS)],
                condition=models.Q(is_active=True),
                index_type="gist",
            ),
        ]

    @property
    def reserved_machines(self):
        return [m for m in (self.machine, self.companion_machine) if m is not None]

    def sync_reservations(self):
        machine_ids = [self.machine_id]
        if self.companion_machine_id and self.companion_machine_id != self.machine_id:
            machine_ids.append(self.companion_machine_id)
        self.reservations.exclude(machine_id__in=machine_ids).delete()
        for machine_id in machine_ids:
            MachineReservation.objects.update_or_create(
                assignment=self,
                machine_id=machine_id,
                defaults={
                    "slot": self.slot,
                    "travel_minutes": self.travel_minutes,
                    "is_active": self.is_active,
                },
            )

    def save(self, *args, **kwargs):
        with transaction.atomic():
            super().save(*args, **kwargs)
            self.sync_reservations()

    def __str__(self):
        return f"Assignment {self.pk or '(new)'}"


class MachineReservation(models.Model):
    """Per-machine reservation row for an Assignment, enforcing overlap checks across primary and companion machines."""

    assignment = models.ForeignKey(Assignment, on_delete=models.CASCADE, related_name="reservations")
    machine = models.ForeignKey("core.Machine", on_delete=models.PROTECT, related_name="reservations")
    slot = DateTimeRangeField()
    travel_minutes = models.PositiveIntegerField(default=0, validators=[MinValueValidator(0)])
    is_active = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["assignment", "machine"], name="unique_reservation_per_assignment_machine",
            ),
            ExclusionConstraint(
                name="no_machine_reservation_overlap",
                expressions=[
                    ("machine", RangeOperators.EQUAL),
                    (
                        Func(F("slot"), F("travel_minutes"), function="ks_machine_occupancy", output_field=DateTimeRangeField()),
                        RangeOperators.OVERLAPS,
                    ),
                ],
                condition=models.Q(is_active=True),
                index_type="gist",
            ),
        ]


def deactivate_assignments(queryset):
    """Deactivate assignments and their machine reservations together."""
    ids = list(queryset.values_list("pk", flat=True))
    if ids:
        Assignment.objects.filter(pk__in=ids).update(is_active=False)
        MachineReservation.objects.filter(assignment_id__in=ids, is_active=True).update(is_active=False)


class RainfallReading(models.Model):
    class Source(models.TextChoices):
        API = "API", "API"
        MANUAL = "MANUAL", "Manual"
        SIMULATED = "SIMULATED", "Simulated"

    village = models.ForeignKey("core.Village", on_delete=models.PROTECT)
    date = models.DateField()
    mm = models.DecimalField(max_digits=6, decimal_places=1, validators=[MinValueValidator(0)])
    source = models.CharField(max_length=9, choices=Source)

    class Meta:
        ordering = ("-date", "village", "pk")
        constraints = [
            models.UniqueConstraint(fields=("village", "date"), name="unique_rainfall_per_village_date"),
        ]

    def __str__(self):
        return f"{self.village} on {self.date}"


class VillageTravel(models.Model):
    """Road travel between two villages, as OSRM measured it. Straight-line estimates are never stored here.

    A cache: delete rows after correcting a village's coordinates and they are fetched again.
    """

    from_village = models.ForeignKey("core.Village", on_delete=models.CASCADE, related_name="+")
    to_village = models.ForeignKey("core.Village", on_delete=models.CASCADE, related_name="+")
    minutes = models.PositiveIntegerField()
    km = models.DecimalField(max_digits=8, decimal_places=2)
    fetched_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("from_village", "to_village"), name="unique_village_travel"),
        ]

    def __str__(self):
        return f"{self.from_village} to {self.to_village}"


class MissedCall(models.Model):
    """A phone number that rang and hung up. Repeat calls from an open record fold into it."""

    class Status(models.TextChoices):
        OPEN = "OPEN", "Open"
        NO_ANSWER = "NO_ANSWER", "No answer"
        BOOKED = "BOOKED", "Booked"
        CLOSED = "CLOSED", "Closed"

    phone = models.CharField(max_length=15, help_text="Normalised 10-digit Indian mobile number.")
    farmer = models.ForeignKey("core.Farmer", on_delete=models.SET_NULL, null=True, blank=True)
    first_at = models.DateTimeField(default=timezone.now)
    last_at = models.DateTimeField(default=timezone.now)
    count = models.PositiveIntegerField(default=1)
    status = models.CharField(max_length=10, choices=Status, default=Status.OPEN)
    attempts = models.PositiveIntegerField(default=0, help_text="Call-back attempts that got no answer.")
    booking = models.ForeignKey(Booking, on_delete=models.SET_NULL, null=True, blank=True, related_name="missed_calls")
    handled_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    notes = models.TextField(blank=True)
    provider = models.CharField(max_length=40, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("first_at", "pk")
        indexes = [models.Index(fields=("phone", "status"), name="missed_call_phone_status_idx")]
        constraints = [
            models.UniqueConstraint(
                fields=["phone"], condition=Q(status__in=["OPEN", "NO_ANSWER"]), name="one_open_missed_call_per_phone",
            ),
        ]

    def __str__(self):
        return f"Missed call from {self.phone}"

