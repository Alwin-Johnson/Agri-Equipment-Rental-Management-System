import json
from decimal import Decimal, ROUND_HALF_UP

from django import forms
from django.db.backends.postgresql.psycopg_any import DateTimeTZRange
from django.db.models import F
from django.urls import reverse
from django.utils import timezone

from core.models import District, Farmer, Machine, MachineType, Operator, Village
from .models import Assignment, Booking, BookingGroup
from .rain import OVERRIDE_LABEL
from .travel import TRAVEL_SPEED_KMH, travel_for


TRAVEL_HELP = f"Leave blank to work it out from the distance ({TRAVEL_SPEED_KMH:g} km/h)."


class BookingFilters(forms.Form):
    q = forms.CharField(label="Search", required=False, widget=forms.TextInput(attrs={"type": "search", "placeholder": "Name or phone"}))
    status = forms.ChoiceField(choices=[("", "Open (default)"), ("all", "All statuses"), *Booking.Status.choices], required=False, widget=forms.HiddenInput)
    machine_type = forms.ModelChoiceField(queryset=MachineType.objects.all(), empty_label="All types", required=False)
    village = forms.ModelChoiceField(queryset=Village.objects.all(), empty_label="All villages", required=False)
    date_from = forms.DateField(label="From date", required=False, widget=forms.DateInput(attrs={"type": "date"}))
    date_to = forms.DateField(label="To date", required=False, widget=forms.DateInput(attrs={"type": "date"}))
    waiting_rain = forms.BooleanField(label="Waiting for rain", required=False)


class BookingForm(forms.ModelForm):
    farmer_search = forms.CharField(label="Find a farmer", required=False, help_text="Type a name or phone number to narrow the farmer list.")

    area_unit = forms.ChoiceField(
        label="Area unit", choices=Booking.AreaUnit.choices, widget=forms.RadioSelect,
    )

    class Meta:
        model = Booking
        fields = ["farmer_search", "farmer", "machine_type", "village", "area_value", "area_unit",
                  "preferred_from", "preferred_to", "source", "group", "notes"]
        labels = {"group": "Booking group", "area_value": "Field area"}
        widgets = {
            "preferred_from": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
            "preferred_to": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
            "notes": forms.Textarea(attrs={"rows": 3}),
        }

    def __init__(self, *args, locked_type=False, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance._state.adding and self.initial.get("area_unit") in (None, ""):
            self.initial["area_unit"] = Booking.AreaUnit.ACRE
        self.fields["farmer_search"].widget.attrs.update({
            "type": "search", "hx-get": reverse("bookings:farmer-options"),
            "hx-trigger": "input changed delay:300ms", "hx-include": "#id_farmer",
            "hx-target": "#id_farmer", "hx-sync": "this:replace",
        })
        self.fields["machine_type"].disabled = locked_type
        if locked_type:
            self.fields["machine_type"].help_text = "Re-plan the current assignment before changing the machine type."
        attrs = {
            "hx-get": reverse("bookings:acres-preview"),
            "hx-include": "#id_area_value, #id_village, [name=area_unit], #id_machine_type, #id_group, #id_preferred_from, #id_preferred_to",
            "hx-target": "#booking-preview", "hx-sync": "closest form:replace",
        }
        if locked_type:
            attrs["hx-vals"] = json.dumps({"machine_type": self.instance.machine_type_id})
        for name in ("area_value", "village", "area_unit", "machine_type", "group", "preferred_from", "preferred_to"):
            widget = self.fields[name].widget
            widget.attrs.update(attrs, **{"hx-trigger": "input changed delay:300ms" if name == "area_value" else "change"})

    def clean(self):
        data = super().clean()
        if all(name in data for name in ("area_value", "area_unit", "village")):
            acres = calculate_acres(data)
            if acres >= Decimal("1000000"):
                self.add_error("area_value", "Enter a smaller field area.")
        return data


class AcresPreview(forms.Form):
    area_value = forms.DecimalField(max_digits=8, decimal_places=2, min_value=Decimal("0.01"), required=False)
    area_unit = forms.ChoiceField(choices=Booking.AreaUnit.choices, required=False)
    village = forms.ModelChoiceField(queryset=Village.objects.select_related("district"), required=False)
    machine_type = forms.ModelChoiceField(queryset=MachineType.objects.all(), required=False)

    group = forms.ModelChoiceField(queryset=BookingGroup.objects.all(), required=False)
    preferred_from = forms.DateField(required=False)
    preferred_to = forms.DateField(required=False)


class AssignmentPrefill(forms.Form):
    machine = forms.IntegerField(required=False, min_value=1, max_value=2**63 - 1)
    operator = forms.IntegerField(required=False, min_value=1, max_value=2**63 - 1)
    start = forms.DateTimeField(required=False)
    end = forms.DateTimeField(required=False)
    travel_minutes = forms.IntegerField(required=False, min_value=0, max_value=2**31 - 1)


def ready_machines(machine_type):
    """Machines of this type that are available and not overdue for service."""
    return Machine.objects.filter(
        machine_type=machine_type, status=Machine.Status.AVAILABLE,
        engine_hours__lt=F("last_service_engine_hours") + F("machine_type__service_interval_hours"),
    )


class GroupForm(forms.ModelForm):
    class Meta:
        model = BookingGroup
        fields = ["name", "sarpanch", "village", "machine_type", "agreed_rate", "notes"]
        labels = {"machine_type": "Default machine type", "agreed_rate": "Agreed rate"}
        widgets = {"notes": forms.Textarea(attrs={"rows": 3})}

    def __init__(self, *args, can_set_rate=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["sarpanch"].queryset = Farmer.objects.filter(is_sarpanch=True).order_by("name")
        self.can_set_rate = can_set_rate
        if not can_set_rate:
            # Disabled fields ignore posted values and keep the stored rate.
            self.fields["agreed_rate"].disabled = True
            self.fields["agreed_rate"].help_text = "Only an owner can set or change the agreed rate."


class AddMemberForm(forms.Form):
    farmer = forms.ModelChoiceField(queryset=Farmer.objects.select_related("village").order_by("name"))
    area_value = forms.DecimalField(label="Field area", max_digits=8, decimal_places=2, min_value=Decimal("0.01"))
    area_unit = forms.ChoiceField(label="Area unit", choices=Booking.AreaUnit.choices, widget=forms.RadioSelect,
                                  initial=Booking.AreaUnit.ACRE)
    village = forms.ModelChoiceField(queryset=Village.objects.all(), required=False)
    machine_type = forms.ModelChoiceField(queryset=MachineType.objects.all(), required=False)
    preferred_from = forms.DateField(widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}))
    preferred_to = forms.DateField(widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}))
    notes = forms.CharField(required=False, widget=forms.Textarea(attrs={"rows": 2}))

    def clean(self):
        data = super().clean()
        if data.get("preferred_from") and data.get("preferred_to") and data["preferred_to"] < data["preferred_from"]:
            self.add_error("preferred_to", "The end date must be on or after the start date.")
        return data


class AssignGroupForm(forms.Form):
    machine = forms.ModelChoiceField(queryset=Machine.objects.none(), help_text="Only ready machines of the group's machine type are listed.")
    operator = forms.ModelChoiceField(queryset=Operator.objects.none(), help_text="Only active operators who can operate this type are listed.")
    start = forms.DateTimeField(label="Start date and time", widget=forms.DateTimeInput(format="%Y-%m-%dT%H:%M", attrs={"type": "datetime-local"}))
    travel_minutes = forms.IntegerField(label="Travel minutes", min_value=0, max_value=2**31 - 1, required=False, help_text=TRAVEL_HELP)
    rain_override = forms.BooleanField(label=OVERRIDE_LABEL, required=False, help_text="Applies to every field in the run that is waiting for rain.")

    def __init__(self, *args, group, rain_waiting=False, **kwargs):
        super().__init__(*args, **kwargs)
        if group.machine_type_id:
            self.fields["machine"].queryset = ready_machines(group.machine_type)
            self.fields["operator"].queryset = Operator.objects.filter(is_active=True, can_operate=group.machine_type)
        if not rain_waiting:
            del self.fields["rain_override"]

    def clean_travel_minutes(self):
        """Blank means work it out from the villages (see ``assign_group``). A typed 0 stays 0."""
        return self.cleaned_data["travel_minutes"]


def calculate_acres(data):
    area = data["area_value"]
    if data["area_unit"] == Booking.AreaUnit.BIGHA:
        area *= data["village"].district.bigha_to_acre
    return area.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


class AssignmentForm(forms.ModelForm):
    start = forms.DateTimeField(label="Start date and time", widget=forms.DateTimeInput(format="%Y-%m-%dT%H:%M", attrs={"type": "datetime-local"}))
    end = forms.DateTimeField(label="End date and time", widget=forms.DateTimeInput(format="%Y-%m-%dT%H:%M", attrs={"type": "datetime-local"}))
    rain_override = forms.BooleanField(label=OVERRIDE_LABEL, required=False)
    travel_minutes = forms.IntegerField(label="Travel minutes", min_value=0, max_value=2**31 - 1, required=False, help_text=TRAVEL_HELP)

    class Meta:
        model = Assignment
        fields = ["machine", "operator", "start", "end", "travel_minutes"]
        help_texts = {
            "machine": "Only ready machines of this type are listed. Machines that are broken, in service, retired or overdue for service are left out.",
            "operator": "Only active operators who can operate this type are listed.",
        }

    def __init__(self, *args, booking, rain_waiting=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.booking = booking
        # Set by clean() when travel was left blank: (minutes, km, origin village), else None.
        self.travel_info = None
        self.travel_auto = False
        self.fields["machine"].queryset = ready_machines(booking.machine_type)
        self.fields["operator"].queryset = Operator.objects.filter(is_active=True, can_operate=booking.machine_type)
        if not rain_waiting:
            del self.fields["rain_override"]

    def clean(self):
        data = super().clean()
        if data.get("start") and data.get("end"):
            if data["end"] <= data["start"]:
                self.add_error("end", "Choose an end time after the start time.")
            else:
                self.instance.slot = DateTimeTZRange(data["start"], data["end"])
        if data.get("travel_minutes") is None:
            data["travel_minutes"] = 0
            if data.get("machine") and data.get("start"):
                minutes, km, origin = travel_for(data["machine"], self.booking, data["start"])
                data["travel_minutes"] = minutes
                self.travel_info = (minutes, km, origin)
                self.travel_auto = True
        return data


class RainfallFilters(forms.Form):
    district = forms.ModelChoiceField(queryset=District.objects.all(), empty_label="All districts", required=False)


class RainfallReadingForm(forms.Form):
    village = forms.ModelChoiceField(queryset=Village.objects.select_related("district"), label="Village")
    date = forms.DateField(label="Date", widget=forms.DateInput(attrs={"type": "date"}))
    mm = forms.DecimalField(label="Rain (mm)", max_digits=6, decimal_places=1, min_value=Decimal("0"))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        today = timezone.localdate()
        self.fields["date"].initial = today
        self.fields["date"].widget.attrs["max"] = today.isoformat()

    def clean_date(self):
        day = self.cleaned_data["date"]
        if day > timezone.localdate():
            raise forms.ValidationError("Rain can't be recorded for a future date.")
        return day
