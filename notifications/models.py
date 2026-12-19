from django.db import models


class NotificationLog(models.Model):
    class Channel(models.TextChoices):
        TELEGRAM = "TELEGRAM", "Telegram"
        SMS = "SMS", "SMS"
        WHATSAPP = "WHATSAPP", "WhatsApp"
        EMAIL = "EMAIL", "Email"

    class Status(models.TextChoices):
        QUEUED = "QUEUED", "Queued"
        SENT = "SENT", "Sent"
        FAILED = "FAILED", "Failed"
        NO_CHANNEL = "NO_CHANNEL", "No channel"

    farmer = models.ForeignKey("core.Farmer", on_delete=models.PROTECT, null=True, blank=True)
    operator = models.ForeignKey("core.Operator", on_delete=models.PROTECT, null=True, blank=True)
    channel = models.CharField(max_length=8, choices=Channel)
    template_key = models.CharField(max_length=100)
    text = models.TextField()
    status = models.CharField(max_length=10, choices=Status, default=Status.QUEUED)
    error = models.TextField(blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-created_at", "-pk")

    def __str__(self):
        return f"{self.template_key} ({self.get_status_display()})"
