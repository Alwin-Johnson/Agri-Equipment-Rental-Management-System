from django import forms
from django.contrib.auth import get_user_model, password_validation
from django.contrib.auth.forms import SetPasswordForm, UserCreationForm
from django.contrib.auth.models import Group
from django.db import transaction
from django.db.models import Q

from .forms import clean_indian_phone
from .models import District, MachineType, Operator, TelegramBookingLimits, Village

STAFF_ROLE_NAMES = ("Owner", "Admin", "Operator", "Mechanic")
STAFF_ROLE_CHOICES = [(name, name) for name in STAFF_ROLE_NAMES]


class MachineTypeForm(forms.ModelForm):
    class Meta:
        model = MachineType
        fields = ["name", "code", "billing_unit", "rate", "needs_rain_to_open", "service_interval_hours", "follow_up_type", "voice_aliases"]
        widgets = {"voice_aliases": forms.Textarea(attrs={"rows": 3})}
        labels = {"service_interval_hours": "Service interval (hours)", "follow_up_type": "Offer afterwards"}
        help_texts = {
            "code": "Short identifier used internally, for example seed-drill.",
            "rate": "A new rate applies to new bills only. Bills already issued keep their rate.",
            "needs_rain_to_open": "Sowing machines wait for 100 mm of rain.",
            "service_interval_hours": "Engine hours between scheduled services.",
            "follow_up_type": "Offered to the farmer in Telegram after a job of this type completes, for example a straw reaper after a combine. Leave blank for none.",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.fields["follow_up_type"].queryset = MachineType.objects.exclude(pk=self.instance.pk)


class DistrictForm(forms.ModelForm):
    class Meta:
        model = District
        fields = ["name", "bigha_to_acre"]
        labels = {"bigha_to_acre": "Bigha-to-acre factor"}
        help_texts = {
            "bigha_to_acre": "1 bigha = ? acres in this district. Changing a factor affects new bookings only.",
        }

    def clean_bigha_to_acre(self):
        factor = self.cleaned_data.get("bigha_to_acre")
        if factor is not None and (factor <= 0 or factor >= 5):
            raise forms.ValidationError("Enter a factor greater than 0 and less than 5.")
        return factor


class VillageForm(forms.ModelForm):
    class Meta:
        model = Village
        fields = ["name", "district", "lat", "lng", "voice_aliases"]
        widgets = {"voice_aliases": forms.Textarea(attrs={"rows": 3})}
        labels = {"lat": "Latitude", "lng": "Longitude"}
        help_texts = {
            "lat": "Indore region is roughly between 21 and 24.",
            "lng": "Indore region is roughly between 74 and 78.",
        }

    def clean(self):
        data = super().clean()
        name = data.get("name")
        district = data.get("district")
        if name and district:
            if Village.objects.filter(name=name, district=district).exclude(pk=self.instance.pk).exists():
                self.add_error("name", "This village already exists in the selected district.")
        return data


class TelegramBookingLimitsForm(forms.ModelForm):
    class Meta:
        model = TelegramBookingLimits
        fields = ["max_area_acres", "max_advance_days", "max_range_days"]
        labels = {
            "max_area_acres": "Maximum field area (acres)",
            "max_advance_days": "Maximum days in advance",
            "max_range_days": "Maximum date window (days)",
        }
        help_texts = {
            "max_area_acres": "Applies after converting bigha to acres.",
            "max_advance_days": "Enter 0 to allow bookings for today only.",
            "max_range_days": "Maximum days between the start and end dates. Enter 0 for a single day.",
        }


class OperatorFilters(forms.Form):
    q = forms.CharField(
        label="Search", required=False,
        widget=forms.TextInput(attrs={"type": "search", "placeholder": "Name or phone"}),
    )
    status = forms.ChoiceField(
        choices=[("", "All statuses"), ("active", "Active"), ("inactive", "Inactive")],
        required=False,
    )
    machine_type = forms.ModelChoiceField(
        queryset=MachineType.objects.all(), empty_label="All machine types", required=False,
    )


class OperatorForm(forms.ModelForm):
    phone = forms.CharField(
        max_length=40,
        widget=forms.TextInput(attrs={"type": "tel", "autocomplete": "tel"}),
        help_text="Enter a 10-digit Indian mobile number. You can include +91.",
    )
    can_operate = forms.ModelMultipleChoiceField(
        queryset=MachineType.objects.all(),
        widget=forms.CheckboxSelectMultiple,
        required=False,
        label="Can operate",
    )
    user = forms.ModelChoiceField(
        queryset=get_user_model().objects.none(),
        required=False,
        label="Linked login",
        empty_label="No login linked",
    )

    class Meta:
        model = Operator
        fields = ["name", "phone", "hourly_pay", "user", "can_operate", "is_active"]
        labels = {"is_active": "Active"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        available = Q(operator__isnull=True)
        if self.instance.pk and self.instance.user_id:
            available |= Q(pk=self.instance.user_id)
        self.fields["user"].queryset = (
            get_user_model().objects.filter(groups__name="Operator")
            .filter(available)
            .order_by("username")
            .distinct()
        )

    def clean_phone(self):
        return clean_indian_phone(
            self.cleaned_data["phone"], Operator, self.instance.pk, "An operator already uses this phone number.",
        )


class StaffFilters(forms.Form):
    q = forms.CharField(
        label="Search", required=False,
        widget=forms.TextInput(attrs={"type": "search", "placeholder": "Username or name"}),
    )
    role = forms.ChoiceField(
        choices=[("", "All roles"), *STAFF_ROLE_CHOICES, ("Superuser", "Superuser")],
        required=False,
    )


class StaffCreateForm(UserCreationForm):
    first_name = forms.CharField(max_length=150, required=True, label="First name")
    last_name = forms.CharField(max_length=150, required=False, label="Last name")
    role = forms.ChoiceField(choices=STAFF_ROLE_CHOICES, widget=forms.RadioSelect, label="Role")

    class Meta(UserCreationForm.Meta):
        model = get_user_model()
        fields = ("username", "first_name", "last_name", "role", "password1", "password2")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["username"].help_text = "150 characters or fewer. Letters, digits and @/./+/-/_ only."
        self.fields["password1"].help_text = " ".join(password_validation.password_validators_help_texts())

    def save(self, commit=True):
        user = super().save(commit=False)
        role = self.cleaned_data["role"]
        user.is_superuser = False
        user.is_staff = role == "Owner"
        if commit:
            with transaction.atomic():
                user.save()
                user.groups.set([Group.objects.get(name=role)])
        return user


class StaffEditForm(forms.ModelForm):
    first_name = forms.CharField(max_length=150, required=False, label="First name")
    last_name = forms.CharField(max_length=150, required=False, label="Last name")
    role = forms.ChoiceField(choices=STAFF_ROLE_CHOICES, widget=forms.RadioSelect, label="Role")

    class Meta:
        model = get_user_model()
        fields = ["first_name", "last_name", "role", "is_active"]
        labels = {"is_active": "Active"}

    def __init__(self, *args, actor=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.actor = actor
        if self.instance.pk:
            current_role = (
                self.instance.groups.filter(name__in=STAFF_ROLE_NAMES)
                .values_list("name", flat=True)
                .first()
            )
            if current_role:
                self.initial.setdefault("role", current_role)

    def clean(self):
        data = super().clean()
        if not self.instance.pk:
            return data
        role = data.get("role")
        is_active = data.get("is_active")
        if self.actor and self.actor.pk == self.instance.pk:
            if self.instance.groups.filter(name="Owner").exists() and role and role != "Owner":
                self.add_error("role", "You cannot remove your own Owner role.")
            if is_active is False:
                self.add_error("is_active", "You cannot deactivate your own login.")
        was_active_owner = self.instance.is_active and self.instance.groups.filter(name="Owner").exists()
        will_be_active_owner = bool(is_active) and role == "Owner"
        if was_active_owner and not will_be_active_owner:
            User = get_user_model()
            if not User.objects.filter(is_active=True, groups__name="Owner").exclude(pk=self.instance.pk).exists():
                raise forms.ValidationError("There must be at least one active Owner.")
        return data

    def save(self, commit=True):
        user = super().save(commit=False)
        role = self.cleaned_data["role"]
        user.is_superuser = False
        user.is_staff = role == "Owner"
        if commit:
            with transaction.atomic():
                user.save()
                user.groups.set([Group.objects.get(name=role)])
        return user


class StaffSetPasswordForm(SetPasswordForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["new_password1"].help_text = " ".join(password_validation.password_validators_help_texts())
