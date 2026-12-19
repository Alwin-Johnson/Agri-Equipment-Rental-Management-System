from django.db import migrations, models


def copy_legacy_crop(apps, schema_editor):
    Booking = apps.get_model("bookings", "Booking")
    prefix = "फसल / Crop: "
    for booking in Booking.objects.using(schema_editor.connection.alias).filter(notes__startswith=prefix).iterator():
        first_line = booking.notes.splitlines()[0]
        crop = first_line[len(prefix):].strip()
        if crop:
            Booking.objects.using(schema_editor.connection.alias).filter(pk=booking.pk).update(crop=crop[:100])


class Migration(migrations.Migration):
    dependencies = [("bookings", "0005_machine_occupancy_constraint")]

    operations = [
        migrations.AddField(
            model_name="booking",
            name="crop",
            field=models.CharField(blank=True, max_length=100),
        ),
        migrations.RunPython(copy_legacy_crop, migrations.RunPython.noop),
    ]
