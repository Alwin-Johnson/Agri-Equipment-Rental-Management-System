from io import StringIO

import pytest
from django.core.management import call_command
from django.db import connection

NEW = [
    "0008_farmfield",
    "0009_merge_0008_farmfield_0008_machine_type_diesel_norm",
    "0010_mechanic",
]
OLD = ["0010_farmfield", "0009_mechanic"]


def core_rows():
    with connection.cursor() as cursor:
        cursor.execute("SELECT name FROM django_migrations WHERE app = 'core'")
        return {row[0] for row in cursor.fetchall()}


def set_rows(add=(), remove=()):
    with connection.cursor() as cursor:
        for name in remove:
            cursor.execute("DELETE FROM django_migrations WHERE app = 'core' AND name = %s", [name])
        for name in add:
            cursor.execute(
                "INSERT INTO django_migrations (app, name, applied) VALUES ('core', %s, now())", [name]
            )


def run():
    out = StringIO()
    call_command("repair_migration_history", stdout=out)
    return out.getvalue()


@pytest.mark.django_db
def test_nothing_to_repair_on_a_healthy_database():
    before = core_rows()
    assert "Nothing to repair" in run()
    assert core_rows() == before


@pytest.mark.django_db
def test_renamed_chain_is_repaired_and_second_run_is_idempotent():
    set_rows(add=OLD, remove=NEW)
    out = run()
    rows = core_rows()
    assert set(NEW) <= rows
    assert not set(OLD) & rows
    assert "0010_mechanic" in out and "Nothing to repair" not in out
    assert "Nothing to repair" in run()
    assert core_rows() == rows


@pytest.mark.django_db
def test_stale_old_rows_are_removed_when_new_ones_exist():
    set_rows(add=OLD)
    run()
    rows = core_rows()
    assert not set(OLD) & rows
    assert set(NEW) <= rows
