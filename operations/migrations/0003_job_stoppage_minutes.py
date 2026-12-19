import django.core.validators
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("operations", "0002_job_field_photo")]

    operations = [
        migrations.AddField(
            model_name="job",
            name="stoppage_minutes",
            field=models.PositiveSmallIntegerField(default=0, validators=[django.core.validators.MaxValueValidator(1440)]),
        ),
    ]
