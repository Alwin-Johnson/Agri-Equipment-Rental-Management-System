import django.core.validators
import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("billing", "0002_bill_dispute_resolution"),
        ("operations", "0005_sparepartusage"),
    ]

    operations = [
        migrations.CreateModel(
            name="ToolDepositRefund",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("amount", models.DecimalField(decimal_places=2, max_digits=10, validators=[django.core.validators.MinValueValidator(0.01)])),
                ("method", models.CharField(choices=[("CASH", "Cash"), ("UPI", "UPI"), ("OTHER", "Other")], max_length=5)),
                ("refunded_at", models.DateTimeField()),
                ("reference", models.CharField(blank=True, max_length=120)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("checkout", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="deposit_refunds", to="operations.toolcheckout")),
            ],
            options={"ordering": ("-refunded_at", "-pk")},
        ),
    ]
