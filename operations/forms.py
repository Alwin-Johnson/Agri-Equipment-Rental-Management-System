from datetime import timedelta

from django import forms
from django.urls import reverse
from django.utils import timezone

from core.models import Farmer
from .models import Breakdown, Job, ServiceLog, SparePart, Tool

# Form fields a staff member can use to pick spare parts. Each part gets one optional quantity field.
SPARE_FIELD_PREFIX = "spare_"


class SpareUsageMixin:
    """Adds one optional quantity field per spare part. Use spare_usage() after validation."""

    def add_spare_fields(self):
        self.spare_parts = list(SparePart.objects.order_by("name", "pk"))
        for part in self.spare_parts:
            self.fields[f"{SPARE_FIELD_PREFIX}{part.pk}"] = forms.IntegerField(
                label=part.name, required=False, min_value=0,
                help_text=f"{part.stock_qty} in stock. Leave blank if none were used.",
            )

    def spare_usage(self):
        usage = []
        for part in self.spare_parts:
            quantity = self.cleaned_data.get(f"{SPARE_FIELD_PREFIX}{part.pk}") or 0
            if quantity:
                usage.append((part, quantity))
        return usage


class ServiceForm(SpareUsageMixin, forms.ModelForm):
    class Meta:
        model = ServiceLog
        fields = ["done_on", "engine_hours_at_service", "cost", "notes"]
        labels = {"done_on": "Service date", "cost": "Cost (₹)"}
        widgets = {
            "done_on": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
            "notes": forms.Textarea(attrs={"rows": 3}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.add_spare_fields()


class BreakdownForm(forms.ModelForm):
    class Meta:
        model = Breakdown
        fields = ["description"]
        widgets = {"description": forms.Textarea(attrs={"rows": 4})}


class MarkFixedForm(SpareUsageMixin, forms.Form):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.add_spare_fields()


class DieselFillForm(forms.Form):
    filled_at = forms.DateTimeField(
        label="Filled at",
        widget=forms.DateTimeInput(attrs={"type": "datetime-local"}, format="%Y-%m-%dT%H:%M"),
    )
    litres = forms.DecimalField(label="Litres", max_digits=8, decimal_places=2, min_value=0.01)
    cost = forms.DecimalField(label="Cost (₹)", max_digits=10, decimal_places=2, min_value=0)
    job = forms.ModelChoiceField(label="Job", queryset=Job.objects.none(), required=False,
                                 empty_label="Not linked to a job")

    def __init__(self, *args, machine, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.is_bound:
            self.fields["filled_at"].initial = timezone.localtime().strftime("%Y-%m-%dT%H:%M")
        recent = Job.objects.filter(assignment__machine=machine).order_by("-pk").values_list("pk", flat=True)[:30]
        self.fields["job"].queryset = (
            Job.objects.filter(pk__in=list(recent)).select_related("assignment__booking__farmer").order_by("-pk")
        )
        self.fields["job"].label_from_instance = lambda job: (
            f"Booking #{job.assignment.booking_id}, {job.assignment.booking.farmer.name}"
            f"{' (started)' if job.started_at else ''}"
        )


class SparePartForm(forms.ModelForm):
    class Meta:
        model = SparePart
        fields = ["name", "stock_qty", "min_qty"]
        labels = {"stock_qty": "Stock in hand", "min_qty": "Warn below"}
        help_texts = {
            "min_qty": "Shown as low stock on Today when the stock in hand is below this number.",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            # Stock changes go through restock or usage, so they stay traceable.
            del self.fields["stock_qty"]


class RestockForm(forms.Form):
    quantity = forms.IntegerField(label="Quantity received", min_value=1)


class ToolForm(forms.ModelForm):
    class Meta:
        model = Tool
        fields = ["name", "kind", "daily_rate", "deposit"]
        labels = {"daily_rate": "Rate per day (₹)", "deposit": "Deposit (₹)"}


class ToolCheckoutForm(forms.Form):
    tool = forms.ModelChoiceField(label="Tool", queryset=Tool.objects.none())
    farmer_search = forms.CharField(
        label="Find a farmer", required=False,
        help_text="Type a name or phone number to narrow the farmer list.",
        widget=forms.TextInput(attrs={
            "type": "search", "hx-trigger": "input changed delay:300ms", "hx-include": "#id_farmer",
            "hx-target": "#id_farmer", "hx-sync": "this:replace",
        }),
    )
    farmer = forms.ModelChoiceField(label="Farmer", queryset=Farmer.objects.select_related("village").order_by("name"))
    due_back = forms.DateField(label="Due back", widget=forms.DateInput(attrs={"type": "date"}))
    condition_out = forms.CharField(label="Condition when taken", required=False, widget=forms.Textarea(attrs={"rows": 2}))
    # Set when handing over a farmer's bot request (see operations/tool_requests.py).
    tool_request = forms.IntegerField(required=False, widget=forms.HiddenInput)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["tool"].queryset = Tool.objects.filter(status=Tool.Status.AVAILABLE).order_by("name", "pk")
        self.fields["tool"].label_from_instance = lambda tool: (
            f"{tool.name}, ₹{tool.daily_rate:,.0f} a day, ₹{tool.deposit:,.0f} deposit"
        )
        # Same farmer search as the booking form: the options endpoint replaces #id_farmer.
        self.fields["farmer_search"].widget.attrs["hx-get"] = reverse("bookings:farmer-options")
        if not self.is_bound:
            self.fields["due_back"].initial = timezone.localdate() + timedelta(days=1)


class ToolReturnForm(forms.Form):
    returned_at = forms.DateTimeField(
        label="Returned at",
        widget=forms.DateTimeInput(attrs={"type": "datetime-local"}, format="%Y-%m-%dT%H:%M"),
    )
    condition_in = forms.CharField(label="Condition on return", required=False, widget=forms.Textarea(attrs={"rows": 2}))
    damage_deduction = forms.DecimalField(
        label="Damage deduction (₹)", required=False, max_digits=10, decimal_places=2, min_value=0,
        help_text="Taken from the deposit. A tool with damage goes to repair.",
    )
    refund_amount = forms.DecimalField(
        label="Deposit actually refunded (₹)", required=False, max_digits=10, decimal_places=2, min_value=0,
        help_text="Leave blank if no money was handed back yet. You can record the refund later.",
    )
    refund_method = forms.ChoiceField(
        label="Refund method", required=False,
        choices=(("", "Not refunded"), ("CASH", "Cash"), ("UPI", "UPI"), ("OTHER", "Other")),
    )
    refund_reference = forms.CharField(label="Refund reference", required=False, max_length=120)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.is_bound:
            self.fields["returned_at"].initial = timezone.localtime().strftime("%Y-%m-%dT%H:%M")

    def clean(self):
        cleaned = super().clean()
        if (cleaned.get("refund_amount") or 0) > 0 and not cleaned.get("refund_method"):
            self.add_error("refund_method", "Choose how the deposit was refunded.")
        return cleaned


class ToolDepositRefundForm(forms.Form):
    amount = forms.DecimalField(label="Amount refunded (₹)", max_digits=10, decimal_places=2, min_value=0.01)
    method = forms.ChoiceField(label="Refund method", choices=(("CASH", "Cash"), ("UPI", "UPI"), ("OTHER", "Other")))
    reference = forms.CharField(label="Refund reference", required=False, max_length=120)
