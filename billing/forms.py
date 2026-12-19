from django import forms

from core.models import Village
from .models import Bill, Payment


class BillFilters(forms.Form):
    status = forms.ChoiceField(choices=[
        ("unpaid", "Unpaid"), ("all", "All"), *Bill.Status.choices,
    ], required=False, widget=forms.RadioSelect)
    overdue = forms.BooleanField(label="Overdue only", required=False)
    village = forms.ModelChoiceField(queryset=Village.objects.all(), empty_label="All villages", required=False)
    q = forms.CharField(label="Search", required=False, widget=forms.TextInput(attrs={"type": "search", "placeholder": "Name or phone"}))


class DisputeForm(forms.Form):
    quantity = forms.DecimalField(min_value=0, max_digits=8, decimal_places=2)
    note = forms.CharField(
        label="What was agreed", widget=forms.Textarea(attrs={"rows": 3}),
        help_text="For example: farmer and operator agree it was 2.5 hours.",
    )

    def __init__(self, *args, line, paid, **kwargs):
        super().__init__(*args, **kwargs)
        self.line, self.paid = line, paid
        self.fields["quantity"].label = f"{line.get_unit_display()}s to bill"
        self.fields["quantity"].help_text = f"Billed now: {line.quantity.normalize():f}. Keep it to leave the bill as it is."

    def clean_quantity(self):
        quantity = self.cleaned_data["quantity"]
        if quantity * self.line.rate < self.paid:
            raise forms.ValidationError(f"₹{self.paid:.2f} is already paid, so the bill can't be less than that.")
        return quantity


class PaymentForm(forms.ModelForm):
    class Meta:
        model = Payment
        fields = ["amount", "method", "paid_at", "reference"]
        labels = {"amount": "Amount (₹)", "paid_at": "Payment date and time"}
        widgets = {"paid_at": forms.DateTimeInput(format="%Y-%m-%dT%H:%M", attrs={"type": "datetime-local"})}

    def __init__(self, *args, balance, **kwargs):
        super().__init__(*args, **kwargs)
        self.balance = balance

    def clean_amount(self):
        amount = self.cleaned_data["amount"]
        if amount <= 0:
            raise forms.ValidationError("Enter an amount greater than zero.")
        if amount > self.balance:
            raise forms.ValidationError("Enter an amount no greater than the bill balance.")
        return amount
