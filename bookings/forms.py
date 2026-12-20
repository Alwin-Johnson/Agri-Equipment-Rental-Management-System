import json
from decimal import Decimal
from urllib.parse import urlencode

from django import forms
from django.db.backends.postgresql.psycopg_any import DateTimeTZRange
from django.db.models import F
from django.urls import reverse
from django.utils import timezone

from core.formatting import format_decimal
from core.models import District, FarmField, Farmer, Machine, MachineType, Operator, Village
from .assign_options import assign_options
from .models import Assignment, Booking, BookingGroup
from .rain import OVERRIDE_LABEL
from .groups import slot_length
from .travel import TRAVEL_SPEED_KMH, travel_for


TRAVEL_HELP = f"Leave blank to work it out from the distance ({TRAVEL_SPEED_KMH:g} km/h)."
ASSIGN_TRAVEL_HELP = (
    "Filled in when you pick the slot and machine: the road time shown next to the machine, "
    f"or the straight-line distance at {TRAVEL_SPEED_KMH:g} km/h when no road time is known. Change it if needed."
)


class BookingFilters(forms.Form):
    q = forms.CharField(label="Search", required=False, widget=forms.TextInput(attrs={"type": "search", "placeholder": "Name or phone"}))
    status = forms.ChoiceField(choices=[("", "All"), *Booking.Status.choices], required=False, widget=forms.RadioSelect)
    machine_type = forms.ModelChoiceField(queryset=MachineType.objects.all(), empty_label="All types", required=False)
    village = forms.ModelChoiceField(queryset=Village.objects.all(), empty_label="All villages", required=False)
    date_from = forms.DateField(label="From date", required=False, widget=forms.DateInput(attrs={"type": "date"}))
    date_to = forms.DateField(label="To date", required=False, widget=forms.DateInput(attrs={"type": "date"}))
    waiting_rain = forms.BooleanField(label="Waiting for rain", required=False)


def saved_field_choices(farmer_id, machine_type_id=""):
    """Options for the saved-field picker. Each value is a new-booking link with that field filled in."""
    choices = [("", "Choose a saved field")]
    if not str(farmer_id).isdigit():
        return choices
    for field in FarmField.objects.filter(farmer_id=farmer_id).select_related("village"):
        query = {"farmer": farmer_id, "village": field.village_id, "area_value": field.area_value, "area_unit": field.area_unit}
        if str(machine_type_id).isdigit():
            query["machine_type"] = machine_type_id
        choices.append((f"{reverse('bookings:new')}?{urlencode(query)}", f"{field} ({format_decimal(field.area_acres)} acres)"))
    return choices


class BookingForm(forms.ModelForm):
    farmer_search = forms.CharField(label="Find a farmer", required=False, help_text="Type a name or phone number to narrow the farmer list.")
    # Only fills the form in: picking one reloads the page with that field's village and area.
    saved_field = forms.CharField(
        label="Saved field", required=False, widget=forms.Select,
        help_text="Fields this farmer booked before. Pick one to fill in the village and area.",
    )

    area_unit = forms.ChoiceField(
        label="Area unit", choices=Booking.AreaUnit.choices, widget=forms.RadioSelect,
    )

    class Meta:
        model = Booking
        fields = ["farmer_search", "farmer", "saved_field", "machine_type", "village", "area_value", "area_unit",
                  "crop", "preferred_from", "preferred_to", "source", "group", "notes"]
        labels = {"group": "Booking group", "area_value": "Field area"}
        widgets = {
            "preferred_from": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
            "preferred_to": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
            "notes": forms.Textarea(attrs={"rows": 3}),
            "crop": forms.TextInput(attrs={"list": "crop-options", "autocomplete": "off"}),
        }
        help_texts = {"crop": "Pick a common crop or type another. Leave blank if there is none."}

    def __init__(self, *args, locked_type=False, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance._state.adding and self.initial.get("area_unit") in (None, ""):
            self.initial["area_unit"] = Booking.AreaUnit.ACRE
        self.fields["farmer_search"].widget.attrs.update({
            "type": "search", "hx-get": reverse("bookings:farmer-options"),
            "hx-trigger": "input changed delay:300ms", "hx-include": "#id_farmer",
            "hx-target": "#id_farmer", "hx-sync": "this:replace",
        })
        if self.instance._state.adding:
            farmer_id = self.data.get("farmer") if self.is_bound else self.initial.get("farmer", "")
            machine_type_id = self.data.get("machine_type") if self.is_bound else self.initial.get("machine_type", "")
            self.fields["saved_field"].widget.choices = saved_field_choices(farmer_id or "", machine_type_id or "")
            self.fields["saved_field"].widget.attrs.update({
                "hx-get": reverse("bookings:saved-field-options"), "hx-trigger": "change from:#id_farmer",
                "hx-include": "#id_farmer, #id_machine_type", "onchange": "if (this.value) location.href = this.value",
            })
        else:
            del self.fields["saved_field"]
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
    companion_machine = forms.ModelChoiceField(
        queryset=Machine.objects.none(), required=False,
        help_text="Required companion machine (for example a tractor) reserved alongside this equipment.",
    )
    operator = forms.ModelChoiceField(queryset=Operator.objects.none(), help_text="Only active operators who can operate this type are listed.")
    start = forms.DateTimeField(label="Start date and time", widget=forms.DateTimeInput(format="%Y-%m-%dT%H:%M", attrs={"type": "datetime-local"}))
    travel_minutes = forms.IntegerField(label="Travel minutes", min_value=0, max_value=2**31 - 1, required=False, help_text=TRAVEL_HELP)
    rain_override = forms.BooleanField(label=OVERRIDE_LABEL, required=False, help_text="Applies to every field in the run that is waiting for rain.")

    def __init__(self, *args, group, rain_waiting=False, **kwargs):
        super().__init__(*args, **kwargs)
        required_type = group.machine_type.requires_machine_type if group.machine_type_id else None
        if group.machine_type_id:
            self.fields["machine"].queryset = ready_machines(group.machine_type)
            self.fields["operator"].queryset = Operator.objects.filter(is_active=True, can_operate=group.machine_type)
        if required_type is not None:
            self.fields["companion_machine"].queryset = ready_machines(required_type)
            self.fields["companion_machine"].label = f"Required {required_type.name}"
            self.fields["companion_machine"].required = True
        else:
            del self.fields["companion_machine"]
        if not rain_waiting:
            del self.fields["rain_override"]

    def clean(self):
        data = super().clean()
        if data.get("machine") and data.get("companion_machine") == data.get("machine"):
            self.add_error("companion_machine", "Choose a different companion machine.")
        return data

    def clean_travel_minutes(self):
        """Blank means work it out from the villages (see ``assign_group``). A typed 0 stays 0."""
        return self.cleaned_data["travel_minutes"]


def calculate_acres(data):
    return Booking.calculate_acres(data["area_value"], data["area_unit"], data["village"])


def duration_label(duration):
    """'2 h 15 min', '1 h' or '45 min'."""
    hours, minutes = divmod(int(duration.total_seconds()) // 60, 60)
    return " ".join(part for part in (f"{hours} h" if hours else "", f"{minutes} min" if minutes else "") if part)


class AssignmentForm(forms.ModelForm):
    """Slot first, then machine and operator. With a slot, the lists hold only who is free, nearest first.

    Choosing the start, end or machine reloads the machine and operator lists over HTMX (``assign_options`` view).
    Without that reload the lists hold every ready machine and qualified operator, and the assign view's clash
    checks still refuse anyone busy.
    """

    start = forms.DateTimeField(label="Start date and time", widget=forms.DateTimeInput(format="%Y-%m-%dT%H:%M", attrs={"type": "datetime-local"}))
    end = forms.DateTimeField(label="End date and time", required=False, widget=forms.DateTimeInput(format="%Y-%m-%dT%H:%M", attrs={"type": "datetime-local"}))
    rain_override = forms.BooleanField(label=OVERRIDE_LABEL, required=False)
    travel_minutes = forms.IntegerField(label="Travel minutes", min_value=0, max_value=2**31 - 1, required=False, help_text=ASSIGN_TRAVEL_HELP)

    field_order = ["start", "end", "machine", "companion_machine", "operator", "travel_minutes"]

    class Meta:
        model = Assignment
        fields = ["machine", "companion_machine", "operator", "start", "end", "travel_minutes"]
        help_texts = {
            "machine": "Pick the start time first to list only the machines free then, nearest first. Broken, in service, retired and overdue machines are never listed.",
            "companion_machine": "Companion machine (for example a tractor) reserved alongside this equipment.",
            "operator": "Pick the start time first to list only the operators free then. Only active operators who can operate this type are listed.",
        }

    def __init__(self, *args, booking, rain_waiting=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.booking = booking
        # Set by clean() when travel was left blank: (minutes, km, origin village), else None.
        self.travel_info = None
        self.travel_auto = False
        self.default_length = slot_length(booking)
        self.fields["machine"].queryset = ready_machines(booking.machine_type)
        required_type = booking.machine_type.requires_machine_type
        if required_type is not None:
            self.fields["companion_machine"].queryset = ready_machines(required_type)
            self.fields["companion_machine"].label = f"Required {required_type.name}"
            self.fields["companion_machine"].required = True
        else:
            del self.fields["companion_machine"]
        self.fields["operator"].queryset = Operator.objects.filter(is_active=True, can_operate=booking.machine_type)
        self.fields["start"].help_text = "The machine and operator lists below show who is free for this slot."
        acres = booking.area_acres.normalize()
        self.fields["end"].help_text = (
            f"Leave blank for {duration_label(self.default_length)}, "
            f"worked out from {acres:f} acre{'' if acres == 1 else 's'}."
        )
        reload = {
            "hx-get": reverse("bookings:assign-options", args=[booking.pk]), "hx-trigger": "change",
            "hx-include": "#id_start, #id_end, #id_machine, #id_operator", "hx-swap": "none",
            "hx-sync": "closest form:replace",
        }
        oob = "#id_machine_field, #id_companion_machine_field, #id_operator_field" if required_type else "#id_machine_field, #id_operator_field"
        for name in ("start", "end"):
            self.fields[name].widget.attrs.update(reload, **{"hx-select-oob": oob + ", #id_travel_minutes_field"})
        self.fields["machine"].widget.attrs.update(reload, **{"hx-select-oob": "#id_operator_field, #id_travel_minutes_field"})
        if not rain_waiting:
            del self.fields["rain_override"]

    def offer_free(self, start, end):
        """Limit the machine and operator lists to who is free from ``start`` to ``end``, best first.

        Changes only what the lists show; validation still accepts any ready machine and qualified operator.
        An unbound form also preselects the best (or the still-free requested) machine and operator.
        """
        # Read the raw values: a BoundField caches its value, and the initial values may change below.
        values = self.data if self.is_bound else self.initial
        if not end or end <= start:
            end = start + self.default_length
        selected = str(values.get("machine") or "")
        companion_qs = self.fields["companion_machine"].queryset if "companion_machine" in self.fields else None
        result = assign_options(
            self.booking, start, end,
            self.fields["machine"].queryset, self.fields["operator"].queryset,
            int(selected) if selected.isascii() and selected.isdigit() else None,
            companion_machines=companion_qs,
        )
        if companion_qs is not None:
            machines, operators, companions = result
        else:
            machines, operators = result
            companions = None
        lists = {
            "machine": (machines, "Pick a machine", "No machine is free for this slot",
                        "Ready machines free for this slot with their travel time, nearest first."),
            "operator": (operators, "Pick an operator", "No operator is free for this slot",
                         "Operators free for this slot: whoever is already on the machine first, then the nearest."),
        }
        if companions is not None:
            lists["companion_machine"] = (
                companions, "Pick a companion machine", "No companion machine is free for this slot",
                "Ready companion machines free for this slot, nearest first.",
            )
        for name, (options, pick, none_free, help_text) in lists.items():
            field = self.fields[name]
            field.choices = [("", pick if options else none_free), *((option.item.pk, option.label) for option in options)]
            field.help_text = help_text
            if not self.is_bound and options:
                if str(values.get(name) or "") not in {str(option.item.pk) for option in options}:
                    self.initial[name] = options[0].item.pk
        # Fill in the travel box for the chosen machine, the same way a blank box is worked out on save.
        chosen = str(self.initial.get("machine") or "")
        machine = next((option.item for option in machines if str(option.item.pk) == chosen), None)
        if not self.is_bound and machine is not None:
            self.initial["travel_minutes"] = travel_for(machine, self.booking, start)[0]

    def clean(self):
        data = super().clean()
        if data.get("start") and not data.get("end") and "end" not in self.errors:
            data["end"] = data["start"] + self.default_length
        if data.get("start") and data.get("end"):
            if data["end"] <= data["start"]:
                self.add_error("end", "Choose an end time after the start time.")
            else:
                self.instance.slot = DateTimeTZRange(data["start"], data["end"])
        if data.get("machine") and data.get("companion_machine") == data.get("machine"):
            self.add_error("companion_machine", "Choose a different companion machine.")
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
