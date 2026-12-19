from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("notifications", "0002_notificationlog_whatsapp_channel"),
    ]

    operations = [
        migrations.AlterField(
            model_name="notificationlog",
            name="channel",
            field=models.CharField(
                choices=[
                    ("TELEGRAM", "Telegram"),
                    ("SMS", "SMS"),
                    ("WHATSAPP", "WhatsApp"),
                    ("EMAIL", "Email"),
                ],
                max_length=8,
            ),
        ),
    ]