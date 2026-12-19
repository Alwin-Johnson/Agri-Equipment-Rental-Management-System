from django.db import migrations


def link(apps, schema_editor):
    """Offer a straw reaper after a combine, but only when both types exist (matched by name) and are unambiguous."""
    MachineType = apps.get_model("core", "MachineType")
    combines = list(MachineType.objects.filter(name__icontains="combine", follow_up_type__isnull=True))
    reapers = list(MachineType.objects.filter(name__icontains="straw reaper"))
    if len(reapers) != 1:
        return
    for combine in combines:
        combine.follow_up_type = reapers[0]
        combine.save(update_fields=["follow_up_type"])


class Migration(migrations.Migration):
    dependencies = [("core", "0006_follow_up")]

    operations = [migrations.RunPython(link, migrations.RunPython.noop)]
