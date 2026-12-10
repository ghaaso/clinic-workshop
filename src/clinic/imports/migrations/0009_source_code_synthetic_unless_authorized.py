"""A mapping's source code starts with SYN- unless the owner has authorized real opening files
(D10-05 as amended on 10 November 2026, D11-18).

Migration 0001's check constraint ``imports_mapping_source_synthetic`` (``^SYN-[A-Z0-9-]{1,20}$``)
could not read the owner's authorization, so it is split in two:

- a check constraint ``imports_mapping_source_shape`` that always holds: capital letters, digits
  or dashes, starting with a letter or digit, at most 24 characters (the column's length). Every
  code the old constraint accepted has this shape, so existing rows satisfy it;
- a trigger that refuses a code without the ``SYN-`` prefix (the old pattern, exactly) while
  ``clinic_real_data_allowed('opening_imports')`` (operations 0007) is false, for every role
  that inserts. Mappings are append-only (0002), so it checks INSERT and an UPDATE of the code.

The reverse drops the trigger and the new constraint and adds the old constraint back; it fails,
and changes nothing, if a mapping with a real source code exists by then (mappings are
append-only, so such a row cannot be removed), which is the intended answer.
"""

from __future__ import annotations

from django.db import migrations, models

from clinic.operations.dbguards import SEARCH_PATH, sql

GUARD = f"""
CREATE FUNCTION clinic_imports_mapping_source_synthetic() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
BEGIN
    IF NEW.source_code !~ '^SYN-[A-Z0-9-]{{1,20}}$'
        AND NOT clinic_real_data_allowed('opening_imports') THEN
        RAISE EXCEPTION 'clinic: a source code starts with SYN- until the owner authorizes real '
            'opening files' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_imports_mapping_source_synthetic
    BEFORE INSERT OR UPDATE OF source_code ON clinic_imports_columnmapping
    FOR EACH ROW EXECUTE FUNCTION clinic_imports_mapping_source_synthetic();
"""

GUARD_BEFORE = """
DROP TRIGGER clinic_imports_mapping_source_synthetic ON clinic_imports_columnmapping;
DROP FUNCTION clinic_imports_mapping_source_synthetic();
"""


class Migration(migrations.Migration):
    dependencies = [
        ("clinic_imports", "0008_stock_cutoff_day"),
        ("clinic_operations", "0007_real_data_authorization"),
    ]

    operations = [
        migrations.RemoveConstraint(
            model_name="columnmapping", name="imports_mapping_source_synthetic"
        ),
        migrations.AddConstraint(
            model_name="columnmapping",
            constraint=models.CheckConstraint(
                condition=models.Q(("source_code__regex", "^[A-Z0-9][A-Z0-9-]{0,23}$")),
                name="imports_mapping_source_shape",
            ),
        ),
        sql(GUARD, GUARD_BEFORE),
    ]
