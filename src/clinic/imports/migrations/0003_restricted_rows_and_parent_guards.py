"""S10 review fixes: a staged batch's restricted flag, and guards on S02's parent rows.

- ``restricted_rows``: set when a cash file naming a salary-paying account is staged, so its raw
  rows are hidden from non-cash.full readers from the start (D10-24); it never changes.
- S02's ``importbatch`` and ``importrow`` rows of a staged S10 batch were writable at the
  database level while submitted or approved (S02 guards them only once posted or abandoned).
  A staged batch's parent keeps its file identity (kind, name, hash, mapping version, author)
  for life, and a staged row's parent keeps its number, key and cells for life and changes in
  nothing once its batch is submitted (the same rule as S10's own row guard, D10-29).
"""

from __future__ import annotations

from django.db import migrations, models

from clinic.operations.dbguards import SEARCH_PATH, sql

PARENT_GUARDS = f"""
CREATE FUNCTION clinic_imports_parent_batch_fixed() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM clinic_imports_stagedbatch WHERE importbatch_ptr_id = OLD.id)
            AND (NEW.id <> OLD.id OR NEW.kind <> OLD.kind
                 OR NEW.source_name <> OLD.source_name
                 OR NEW.source_sha256 <> OLD.source_sha256
                 OR NEW.mapping_version <> OLD.mapping_version
                 OR NEW.created_by_id <> OLD.created_by_id
                 OR NEW.created_at <> OLD.created_at) THEN
        RAISE EXCEPTION 'clinic: a staged import keeps its file, mapping and author'
            USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_imports_parent_batch_fixed
    BEFORE UPDATE ON clinic_operations_importbatch
    FOR EACH ROW EXECUTE FUNCTION clinic_imports_parent_batch_fixed();

CREATE FUNCTION clinic_imports_parent_row_fixed() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE step text;
BEGIN
    SELECT s.stage INTO step
    FROM clinic_imports_stagedrow r
    JOIN clinic_imports_stagedbatch s ON s.importbatch_ptr_id = OLD.batch_id
    WHERE r.importrow_ptr_id = OLD.id;
    IF NOT FOUND THEN
        RETURN NEW;
    END IF;
    IF NEW.id <> OLD.id OR NEW.batch_id <> OLD.batch_id OR NEW.row_number <> OLD.row_number
            OR NEW.source_key <> OLD.source_key OR NEW.data <> OLD.data THEN
        RAISE EXCEPTION 'clinic: a staged row keeps its number and cells'
            USING ERRCODE = 'restrict_violation';
    END IF;
    IF step NOT IN ('staged', 'validated') THEN
        RAISE EXCEPTION 'clinic: the rows of a submitted import do not change'
            USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_imports_parent_row_fixed
    BEFORE UPDATE ON clinic_operations_importrow
    FOR EACH ROW EXECUTE FUNCTION clinic_imports_parent_row_fixed();

CREATE FUNCTION clinic_imports_restricted_fixed() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
BEGIN
    IF NEW.restricted_rows <> OLD.restricted_rows THEN
        RAISE EXCEPTION 'clinic: a staged batch keeps its restriction'
            USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_imports_stagedbatch_restricted
    BEFORE UPDATE ON clinic_imports_stagedbatch
    FOR EACH ROW EXECUTE FUNCTION clinic_imports_restricted_fixed();
"""

DROP_PARENT_GUARDS = """
DROP TRIGGER clinic_imports_stagedbatch_restricted ON clinic_imports_stagedbatch;
DROP FUNCTION clinic_imports_restricted_fixed();
DROP TRIGGER clinic_imports_parent_row_fixed ON clinic_operations_importrow;
DROP FUNCTION clinic_imports_parent_row_fixed();
DROP TRIGGER clinic_imports_parent_batch_fixed ON clinic_operations_importbatch;
DROP FUNCTION clinic_imports_parent_batch_fixed();
"""


class Migration(migrations.Migration):
    dependencies = [("clinic_imports", "0002_import_guards")]

    operations = [
        migrations.AddField(
            model_name="stagedbatch",
            name="restricted_rows",
            field=models.BooleanField(default=False),
        ),
        sql(PARENT_GUARDS, DROP_PARENT_GUARDS),
    ]
