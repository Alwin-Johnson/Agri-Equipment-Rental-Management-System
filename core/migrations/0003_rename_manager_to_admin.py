from django.apps import apps as installed_apps
from django.contrib.auth.management import create_permissions
from django.db import migrations
from django.db.models import Q


OWNER_APPS = ("core", "bookings", "operations", "billing", "notifications")


def owner_permissions(apps, alias):
    return apps.get_model("auth", "Permission").objects.using(alias).filter(
        Q(content_type__app_label__in=OWNER_APPS)
        | Q(content_type__app_label="auth", content_type__model="user")
    )


def forwards(apps, schema_editor):
    alias = schema_editor.connection.alias
    groups = apps.get_model("auth", "Group").objects.using(alias)
    manager = groups.filter(name="Manager").first()
    if manager is None:
        admin, _ = groups.get_or_create(name="Admin")
    else:
        manager.name = "Admin"
        manager.save(update_fields=["name"])
        admin = manager
    admin.permissions.clear()

    # Fresh databases normally receive model permissions after migrations finish.
    for label in (*OWNER_APPS, "auth"):
        create_permissions(installed_apps.get_app_config(label), apps=apps, using=alias, verbosity=0)
    owner, _ = groups.get_or_create(name="Owner")
    owner.permissions.add(*owner_permissions(apps, alias))


def backwards(apps, schema_editor):
    alias = schema_editor.connection.alias
    groups = apps.get_model("auth", "Group").objects.using(alias)
    groups.filter(name="Admin").update(name="Manager")
    if owner := groups.filter(name="Owner").first():
        owner.permissions.remove(*owner_permissions(apps, alias))


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0002_create_auth_groups"),
        ("bookings", "0002_assignment_booking_fk_one_active"),
        ("operations", "0001_initial"),
        ("billing", "0001_initial"),
        ("notifications", "0001_initial"),
    ]

    operations = [migrations.RunPython(forwards, backwards)]
