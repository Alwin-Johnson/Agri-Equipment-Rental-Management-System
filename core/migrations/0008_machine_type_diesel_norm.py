from decimal import Decimal

import django.core.validators
from django.db import migrations, models


# Starting norms for the types the business already runs. Only blank norms are filled, so a norm set in
# Settings is never overwritten.
DEFAULT_NORMS = (
    (("tractor", "rotavator"), Decimal("5.00")),
    (("seed drill",), Decimal("4.50")),
    (("combine",), Decimal("12.00")),
    (("straw reaper",), Decimal("5.00")),
)


def set_default_norms(apps, schema_editor):
    MachineType = apps.get_model("core", "MachineType")
    for machine_type in MachineType.objects.filter(expected_litres_per_hour__isnull=True):
        name = machine_type.name.lower()
        for words, norm in DEFAULT_NORMS:
            if any(word in name for word in words):
                machine_type.expected_litres_per_hour = norm
                machine_type.save(update_fields=["expected_litres_per_hour"])
                break


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0007_link_combine_to_straw_reaper"),
    ]

    operations = [
        migrations.AddField(
            model_name="machinetype",
            name="expected_litres_per_hour",
            field=models.DecimalField(
                blank=True, decimal_places=2, max_digits=8, null=True,
                help_text="Diesel this type should use per engine hour. Blank turns the diesel-loss check off.",
                validators=[django.core.validators.MinValueValidator(0)],
            ),
        ),
        migrations.RunPython(set_default_norms, migrations.RunPython.noop),
    ]
