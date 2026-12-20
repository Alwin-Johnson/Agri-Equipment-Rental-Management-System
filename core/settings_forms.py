import re

from django import forms
from django.contrib.auth import get_user_model, password_validation
from django.contrib.auth.forms import SetPasswordForm, UserCreationForm
from django.contrib.auth.models import Group
from django.contrib.auth.validators import UnicodeUsernameValidator
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q

from .forms import clean_indian_phone
from .models import District, Machine, MachineType, Mechanic, Operator, OperatorUnavailability, TelegramBookingLimits, Village

STAFF_ROLE_NAMES = ("Owner", "Admin", "Operator", "Mechanic")
STAFF_ROLE_CHOICES = [(name, name) for name in STAFF_ROLE_NAMES]


class MachineTypeForm(forms.ModelForm):
    class Meta:
        model = MachineType
        fields = ["name", "code", "billing_unit", "rate", "needs_rain_to_open", "service_interval_hours", "expected_litres_per_hour", "requires_machine_type", "follow_up_type", "voice_aliases"]
        widgets = {"voice_aliases": forms.Textarea(attrs={"rows": 3})}
        labels = {
            "service_interval_hours": "Service interval (hours)",
            "expected_litres_per_hour": "Diesel norm (litres per engine hour)",
            "requires_machine_type": "Requires companion machine",
            "follow_up_type": "Offer afterwards",
        }
        help_texts = {
            "code": "Short identifier used internally, for example seed-drill.",
            "rate": "A new rate applies to new bills only. Bills already issued keep their rate.",
            "needs_rain_to_open": "Sowing machines wait for 100 mm of rain.",
            "service_interval_hours": "Engine hours between scheduled services.",
            "expected_litres_per_hour": "Litres a machine of this type should burn per engine hour. Fills well above this for the work done are flagged. Leave blank to skip the check.",
            "requires_machine_type": "Companion machine type (for example a tractor) that must be reserved alongside this equipment. Leave blank for standalone machines.",
            "follow_up_type": "Offered to the farmer in Telegram after a job of this type completes, for example a straw reaper after a combine. Leave blank for none.",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.fields["requires_machine_type"].queryset = MachineType.objects.exclude(pk=self.instance.pk)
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


PORTAL_FIELD_NAMES = ["link_user", "username", "password1", "password2"]
OPERATOR_LOGIN_BLOCKED_GROUPS = ("Owner", "Admin")


def is_operator_login(user):
    """True for a plain Operator-group login: never staff, superuser, Owner or Admin."""
    return (
        user.groups.filter(name="Operator").exists()
        and not user.is_staff
        and not user.is_superuser
        and not user.groups.filter(name__in=OPERATOR_LOGIN_BLOCKED_GROUPS).exists()
    )


def linkable_operator_logins():
    User = get_user_model()
    return (
        User.objects.filter(
            groups__name="Operator", is_active=True, is_staff=False, is_superuser=False, operator__isnull=True,
        )
        .exclude(groups__name__in=OPERATOR_LOGIN_BLOCKED_GROUPS)
        .order_by("username")
        .distinct()
    )


def suggest_username(name):
    """First name, lowercase, letters and digits only; then alwin2, alwin3… if taken."""
    first = name.split()[0] if name.split() else ""
    base = re.sub(r"[^a-z0-9]", "", first.lower()) or "operator"
    User = get_user_model()
    candidate, number = base, 2
    while User.objects.filter(username__iexact=candidate).exists():
        candidate = f"{base}{number}"
        number += 1
    return candidate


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
    link_user = forms.ModelChoiceField(
        queryset=get_user_model().objects.none(),
        required=False,
        label="Or link an existing login",
        empty_label="None",
        help_text="Only unlinked Operator logins are listed. Leave this empty to create a new login.",
    )
    username = forms.CharField(
        max_length=150,
        required=False,
        label="Username",
        validators=[UnicodeUsernameValidator()],
        help_text="Letters, digits and @/./+/-/_ only. Signs in at /login/ and lands on the operator page.",
    )
    password1 = forms.CharField(
        label="Password",
        required=False,
        strip=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
        help_text=" ".join(password_validation.password_validators_help_texts()),
    )
    password2 = forms.CharField(
        label="Confirm password",
        required=False,
        strip=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
    )

    class Meta:
        model = Operator
        fields = ["name", "phone", "hourly_pay", "can_operate", "is_active"]
        labels = {"is_active": "Active"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.user_id:
            # A linked login is managed by its own actions (reset password, remove access).
            for name in PORTAL_FIELD_NAMES:
                del self.fields[name]
            return
        self.fields["link_user"].queryset = linkable_operator_logins()
        if not self.is_bound and self.instance.name:
            self.initial.setdefault("username", suggest_username(self.instance.name))

    def clean_phone(self):
        return clean_indian_phone(
            self.cleaned_data["phone"], Operator, self.instance.pk, "An operator already uses this phone number.",
        )

    def clean(self):
        data = super().clean()
        if self.instance.user_id:
            return data
        link_user = data.get("link_user")
        username = (data.get("username") or "").strip()
        password1 = data.get("password1") or ""
        password2 = data.get("password2") or ""
        wants_new_login = bool(username or password1 or password2)
        if link_user and wants_new_login:
            raise ValidationError("Choose either a new login or an existing one, not both.")
        if not wants_new_login:
            return data
        User = get_user_model()
        if not username:
            self.add_error("username", "Enter a username for the new login.")
        elif User.objects.filter(username__iexact=username).exists():
            self.add_error(
                "username",
                f"That username is taken. Try {suggest_username(data.get('name') or username)}.",
            )
        if not password1:
            self.add_error("password1", "Enter a password for the new login.")
        elif password1 != password2:
            self.add_error("password2", "The two passwords don't match.")
        elif username:
            first, _, last = (data.get("name") or "").partition(" ")
            candidate = User(username=username, first_name=first, last_name=last)
            try:
                password_validation.validate_password(password1, user=candidate)
            except ValidationError as error:
                self.add_error("password1", error)
        return data

    def _create_login(self):
        User = get_user_model()
        first, _, last = self.cleaned_data["name"].partition(" ")
        user = User.objects.create_user(
            username=self.cleaned_data["username"].strip(),
            password=self.cleaned_data["password1"],
            first_name=first,
            last_name=last,
            is_staff=False,
            is_superuser=False,
        )
        user.groups.set([Group.objects.get(name="Operator")])
        return user

    def save(self, commit=True):
        with transaction.atomic():
            if not self.instance.user_id:
                if self.cleaned_data.get("link_user"):
                    self.instance.user = self.cleaned_data["link_user"]
                elif (self.cleaned_data.get("username") or "").strip():
                    self.instance.user = self._create_login()
            return super().save(commit=commit)


class OperatorUnavailabilityForm(forms.ModelForm):
    class Meta:
        model = OperatorUnavailability
        fields = ["start_date", "end_date", "reason"]
        widgets = {
            "start_date": forms.DateInput(attrs={"type": "date"}),
            "end_date": forms.DateInput(attrs={"type": "date"}),
        }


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


class MechanicForm(forms.ModelForm):
    phone = forms.CharField(
        max_length=40,
        widget=forms.TextInput(attrs={"type": "tel", "autocomplete": "tel"}),
        help_text="Enter a 10-digit Indian mobile number. You can include +91. The mechanic links Telegram by sharing this number with the bot.",
    )

    class Meta:
        model = Mechanic
        fields = ["name", "phone", "is_active"]
        labels = {"is_active": "Active"}

    def clean_phone(self):
        return clean_indian_phone(
            self.cleaned_data["phone"], Mechanic, self.instance.pk, "A mechanic already uses this phone number.",
        )
