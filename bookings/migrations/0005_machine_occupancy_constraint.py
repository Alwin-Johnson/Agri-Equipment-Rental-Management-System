import django.contrib.postgres.constraints
import django.contrib.postgres.fields.ranges
from django.contrib.postgres.fields import RangeOperators
from django.db import migrations, models
from django.db.models import F, Func

CREATE_FUNCTION = """
-- A machine is busy from (slot start - travel) to slot end. The slot's own bounds are kept, because a completed
-- job's slot is rewritten with inclusive "[]" bounds. A NULL lower stays NULL (unbounded).
-- IMMUTABLE is safe: subtracting a minutes-only interval from a timestamptz is plain instant arithmetic and does
-- not depend on the session time zone (only day/month interval units would).
CREATE FUNCTION ks_machine_occupancy(slot tstzrange, travel_minutes integer) RETURNS tstzrange
LANGUAGE sql IMMUTABLE PARALLEL SAFE
AS $$
    SELECT CASE
        WHEN isempty(slot) THEN slot
        ELSE tstzrange(
            lower(slot) - make_interval(mins => travel_minutes),
            upper(slot),
            (CASE WHEN lower_inc(slot) THEN '[' ELSE '(' END) || (CASE WHEN upper_inc(slot) THEN ']' ELSE ')' END)
        )
    END
$$;
"""

DROP_FUNCTION = "DROP FUNCTION IF EXISTS ks_machine_occupancy(tstzrange, integer);"


class Migration(migrations.Migration):

    dependencies = [
        ("bookings", "0004_villagetravel"),
    ]

    operations = [
        migrations.RunSQL(CREATE_FUNCTION, reverse_sql=DROP_FUNCTION),
        migrations.RemoveConstraint(model_name="assignment", name="no_machine_double_booking"),
        migrations.AddConstraint(
            model_name="assignment",
            constraint=django.contrib.postgres.constraints.ExclusionConstraint(
                condition=models.Q(("is_active", True)),
                expressions=[
                    ("machine", RangeOperators.EQUAL),
                    (
                        Func(F("slot"), F("travel_minutes"), function="ks_machine_occupancy",
                             output_field=django.contrib.postgres.fields.ranges.DateTimeRangeField()),
                        RangeOperators.OVERLAPS,
                    ),
                ],
                index_type="gist",
                name="no_machine_double_booking",
            ),
        ),
    ]
