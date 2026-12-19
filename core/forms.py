import re

from django import forms

from .machine_status import MACHINE_STATUSES
from .models import Farmer, Machine, MachineType, Village


def clean_indian_phone(raw_phone, model_class, instance_pk, duplicate_message):
    """Normalize an Indian 10-digit mobile number and verify uniqueness."""
    phone = re.sub(r"\s+", "", raw_phone).removeprefix("+91")
    if not re.fullmatch(r"[6-9][0-9]{9}", phone):
        raise forms.ValidationError("Enter a valid 10-digit Indian mobile number.")
    variants = (phone, f"+91{phone}")
    if model_class.objects.filter(phone__in=variants).exclude(pk=instance_pk).exists():
        raise forms.ValidationError(duplicate_message)
    return phone


class MachineFilters(forms.Form):
    machine_type = forms.ModelChoiceField(queryset=MachineType.objects.all(), empty_label="All types", required=False)
    status = forms.ChoiceField(choices=[("", "All statuses"), *((status, status) for status, _ in MACHINE_STATUSES)], required=False)


class FarmerFilters(forms.Form):
    q = forms.CharField(label="Search", required=False, widget=forms.TextInput(attrs={"type": "search", "placeholder": "Name or phone"}))
    village = forms.ModelChoiceField(queryset=Village.objects.all(), empty_label="All villages", required=False)


class MachineForm(forms.ModelForm):
    class Meta:
        model = Machine
        fields = ["name", "registration_no", "machine_type", "status", "engine_hours", "last_service_engine_hours"]
        labels = {"registration_no": "Registration number", "last_service_engine_hours": "Hours at last service"}
        help_texts = {"last_service_engine_hours": "Enter the engine meter reading from the last service."}

    def clean(self):
        data = super().clean()
        if {"engine_hours", "last_service_engine_hours"} <= data.keys():
            if data["last_service_engine_hours"] > data["engine_hours"]:
                self.add_error("last_service_engine_hours", "Use a reading at or below the current engine hours.")
        return data


class FarmerForm(forms.ModelForm):
    phone = forms.CharField(max_length=40, widget=forms.TextInput(attrs={"type": "tel", "autocomplete": "tel"}),
                            help_text="Enter a 10-digit Indian mobile number. You can include +91.")

    class Meta:
        model = Farmer
        fields = ["name", "phone", "village", "preferred_language", "is_sarpanch"]
        labels = {"is_sarpanch": "Sarpanch"}

    def clean_phone(self):
        return clean_indian_phone(
            self.cleaned_data["phone"], Farmer, self.instance.pk, "A farmer already uses this phone number.",
        )
