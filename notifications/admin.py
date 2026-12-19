from django.contrib import admin

from .models import NotificationLog


@admin.register(NotificationLog)
class NotificationLogAdmin(admin.ModelAdmin):
    list_display = ("template_key", "channel", "farmer", "operator", "status", "created_at", "sent_at")
    list_filter = ("channel", "status", "created_at")
    search_fields = ("template_key", "farmer__name", "operator__name", "text", "error")
