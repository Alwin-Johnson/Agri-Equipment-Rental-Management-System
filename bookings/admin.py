from django import forms
from django.contrib import admin

from .models import Assignment, Booking, BookingGroup, RainfallReading, VillageTravel


class BookingForm(forms.ModelForm):
    requires_rain = forms.TypedChoiceField(
        choices=(("", "Use machine type default"), (True, "Yes"), (False, "No")),
        coerce=lambda value: value == "True",
        empty_value=None,
        required=False,
    )

    def clean_requires_rain(self):
        value = self.cleaned_data["requires_rain"]
        if value is None and not self.instance._state.adding:
            return self.instance.requires_rain
        return value


class AssignmentInline(admin.StackedInline):
    model = Assignment
    extra = 0
    can_delete = False


@admin.register(BookingGroup)
class BookingGroupAdmin(admin.ModelAdmin):
    list_display = ("id", "name", "sarpanch", "village", "machine_type", "agreed_rate", "created_at")
    list_filter = ("village", "created_at")
    search_fields = ("sarpanch__name", "sarpanch__phone", "village__name")


@admin.register(Booking)
class BookingAdmin(admin.ModelAdmin):
    form = BookingForm
    list_display = ("id", "farmer", "machine_type", "village", "area_acres", "status", "created_at")
    list_filter = ("status", "source", "requires_rain", "machine_type")
    search_fields = ("farmer__name", "farmer__phone", "village__name")
    readonly_fields = ("area_acres",)
    inlines = (AssignmentInline,)


@admin.register(Assignment)
class AssignmentAdmin(admin.ModelAdmin):
    list_display = ("booking", "machine", "operator", "slot", "travel_minutes", "is_active")
    list_filter = ("is_active", "machine", "operator")
    search_fields = ("booking__farmer__name", "machine__name", "operator__name")


@admin.register(RainfallReading)
class RainfallReadingAdmin(admin.ModelAdmin):
    list_display = ("village", "date", "mm", "source")
    list_filter = ("source", "village", "date")
    search_fields = ("village__name", "village__district__name")


@admin.register(VillageTravel)
class VillageTravelAdmin(admin.ModelAdmin):
    list_display = ("from_village", "to_village", "minutes", "km", "fetched_at")
