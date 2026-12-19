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
