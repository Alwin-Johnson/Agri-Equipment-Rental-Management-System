from django.db import migrations, models
import django.core.validators


def capture_existing_rates(apps, schema_editor):
    Checkout = apps.get_model("operations", "ToolCheckout")
    for checkout in Checkout.objects.filter(returned_at__isnull=True).select_related("tool"):
        checkout.daily_rate_at_checkout = checkout.tool.daily_rate
        checkout.save(update_fields=["daily_rate_at_checkout"])


class Migration(migrations.Migration):
    dependencies = [("operations", "0003_job_stoppage_minutes")]
    operations = [
        migrations.AddField(
            model_name="toolcheckout", name="daily_rate_at_checkout",
            field=models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True,
                                      validators=[django.core.validators.MinValueValidator(0)]),
        ),
        migrations.RunPython(capture_existing_rates, migrations.RunPython.noop),
    ]
