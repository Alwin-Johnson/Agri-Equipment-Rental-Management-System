from django.contrib import admin

from .models import Breakdown, DieselFill, Job, ServiceLog, SparePart, Tool, ToolCheckout


@admin.register(Job)
class JobAdmin(admin.ModelAdmin):
    list_display = ("assignment", "started_at", "ended_at", "acres_covered", "farmer_confirmation")
    list_filter = ("farmer_confirmation", "started_at")
    search_fields = ("assignment__booking__farmer__name", "assignment__machine__name", "notes")


@admin.register(DieselFill)
class DieselFillAdmin(admin.ModelAdmin):
    list_display = ("machine", "job", "litres", "cost", "filled_at")
    list_filter = ("machine", "filled_at")
    search_fields = ("machine__name", "machine__registration_no")


@admin.register(ServiceLog)
class ServiceLogAdmin(admin.ModelAdmin):
    list_display = ("machine", "done_on", "engine_hours_at_service", "cost")
    list_filter = ("machine", "done_on")
    search_fields = ("machine__name", "machine__registration_no", "notes")


@admin.register(Breakdown)
class BreakdownAdmin(admin.ModelAdmin):
    list_display = ("machine", "reported_by", "reported_at", "resolved_at")
    list_filter = ("machine", "reported_at", "resolved_at")
    search_fields = ("machine__name", "reported_by__name", "description")


@admin.register(SparePart)
class SparePartAdmin(admin.ModelAdmin):
    list_display = ("name", "stock_qty", "min_qty", "is_low")
    list_filter = ("stock_qty",)
    search_fields = ("name",)


@admin.register(Tool)
class ToolAdmin(admin.ModelAdmin):
    list_display = ("name", "kind", "status", "daily_rate", "deposit")
    list_filter = ("kind", "status")
    search_fields = ("name",)


@admin.register(ToolCheckout)
class ToolCheckoutAdmin(admin.ModelAdmin):
    list_display = ("tool", "farmer", "checked_out_at", "due_back", "returned_at", "is_overdue")
    list_filter = ("tool__kind", "due_back", "returned_at")
    search_fields = ("tool__name", "farmer__name", "farmer__phone")
