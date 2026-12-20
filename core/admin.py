from django.contrib import admin

from .models import District, FarmField, Farmer, Machine, MachineType, Operator, OperatorUnavailability, Village


@admin.register(District)
class DistrictAdmin(admin.ModelAdmin):
    list_display = ("name", "bigha_to_acre")
    list_filter = ("name",)
    search_fields = ("name",)


@admin.register(Village)
class VillageAdmin(admin.ModelAdmin):
    list_display = ("name", "district", "lat", "lng")
    list_filter = ("district",)
    search_fields = ("name", "district__name")


@admin.register(Farmer)
class FarmerAdmin(admin.ModelAdmin):
    list_display = ("name", "phone", "village", "preferred_language", "is_sarpanch")
    list_filter = ("preferred_language", "is_sarpanch", "village__district")
    search_fields = ("name", "phone", "village__name")


@admin.register(FarmField)
class FarmFieldAdmin(admin.ModelAdmin):
    list_display = ("farmer", "village", "area_value", "area_unit", "area_acres")
    search_fields = ("farmer__name", "farmer__phone", "village__name")


@admin.register(MachineType)
class MachineTypeAdmin(admin.ModelAdmin):
    list_display = ("name", "code", "billing_unit", "rate", "needs_rain_to_open")
    list_filter = ("billing_unit", "needs_rain_to_open")
    search_fields = ("name", "code")


@admin.register(Machine)
class MachineAdmin(admin.ModelAdmin):
    list_display = ("name", "registration_no", "machine_type", "status", "engine_hours", "base_village", "is_service_overdue")
    list_filter = ("status", "machine_type")
    search_fields = ("name", "registration_no", "machine_type__name")
    readonly_fields = ("is_service_overdue",)

    @admin.display(boolean=True, description="Service overdue")
    def is_service_overdue(self, obj):
        if obj and obj.machine_type_id is not None:
            return obj.is_service_overdue
        return None


class OperatorUnavailabilityInline(admin.TabularInline):
    model = OperatorUnavailability
    extra = 0


@admin.register(Operator)
class OperatorAdmin(admin.ModelAdmin):
    list_display = ("name", "phone", "hourly_pay", "is_active")
    list_filter = ("is_active", "can_operate")
    search_fields = ("name", "phone", "user__username")
    filter_horizontal = ("can_operate",)
    inlines = [OperatorUnavailabilityInline]
