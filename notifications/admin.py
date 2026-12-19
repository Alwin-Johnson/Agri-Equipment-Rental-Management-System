from django.contrib import admin
from django.utils.html import format_html

from .models import NotificationLog
from .presentation import notification_status


@admin.register(NotificationLog)
class NotificationLogAdmin(admin.ModelAdmin):
    list_display = ("template_key", "channel", "farmer", "operator", "contact_status", "created_at", "sent_at")
    list_filter = ("channel", "status", "created_at")
    search_fields = ("template_key", "farmer__name", "operator__name", "text", "error")

    @admin.display(description="Status", ordering="status")
    def contact_status(self, log):
        label, tone = notification_status(log)
        colors = {"leaf": "#2F6B3A", "haldi": "#B07A08", "brick": "#B23A2E"}
        if tone:
            return format_html('<span style="color: {}" aria-hidden="true">●</span> {}', colors[tone], label)
        return label
