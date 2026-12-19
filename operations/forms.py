from django import forms

from .models import Breakdown, ServiceLog


class ServiceForm(forms.ModelForm):
    class Meta:
        model = ServiceLog
        fields = ["done_on", "engine_hours_at_service", "cost", "notes"]
        labels = {"done_on": "Service date", "cost": "Cost (₹)"}
        widgets = {
            "done_on": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
            "notes": forms.Textarea(attrs={"rows": 3}),
        }


class BreakdownForm(forms.ModelForm):
    class Meta:
        model = Breakdown
        fields = ["description"]
        widgets = {"description": forms.Textarea(attrs={"rows": 4})}
