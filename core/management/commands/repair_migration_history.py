"""Repair django_migrations on databases that ran the renamed core migration chain.

Between 20 Dec commits 511e9c2/2c51755 and the restore, ``core.0008_farmfield`` was
applied as ``core.0010_farmfield`` and ``core.0009_mechanic`` as such. The restored chain
uses the original names (0008_farmfield, 0009_merge_..., 0010_mechanic). The tables are
identical, so only the django_migrations bookkeeping needs fixing. Safe to run repeatedly.
"""
from django.core.management.base import BaseCommand
from django.db import connection, transaction

from core.models import FarmField, Mechanic

FARMFIELD = [
    "0008_farmfield",
    "0009_merge_0008_farmfield_0008_machine_type_diesel_norm",
]


class Command(BaseCommand):
    help = "Fix django_migrations rows for core after the farmfield/mechanic migration rename."

    def handle(self, *args, **options):
        tables = set(connection.introspection.table_names())
        changes = []
        with transaction.atomic(), connection.cursor() as cursor:
            if FarmField._meta.db_table in tables:
                for name in FARMFIELD:
                    self._ensure(cursor, name, changes)
                self._remove(cursor, "0010_farmfield", changes)
            if Mechanic._meta.db_table in tables:
                self._ensure(cursor, "0010_mechanic", changes)
                self._remove(cursor, "0009_mechanic", changes)
        if changes:
            for line in changes:
                self.stdout.write(line)
        else:
            self.stdout.write("Nothing to repair")

    @staticmethod
    def _ensure(cursor, name, changes):
        cursor.execute("SELECT 1 FROM django_migrations WHERE app = 'core' AND name = %s", [name])
        if not cursor.fetchone():
            cursor.execute(
                "INSERT INTO django_migrations (app, name, applied) VALUES ('core', %s, now())", [name]
            )
            changes.append(f"Recorded core.{name} as applied")

    @staticmethod
    def _remove(cursor, name, changes):
        cursor.execute("DELETE FROM django_migrations WHERE app = 'core' AND name = %s", [name])
        if cursor.rowcount:
            changes.append(f"Removed core.{name} from the history")
