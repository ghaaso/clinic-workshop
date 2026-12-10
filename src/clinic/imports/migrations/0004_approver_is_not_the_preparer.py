"""S10 gate round 1 (G10-11): the approver of a staged batch is never the person who staged it.

The services refuse it already (``openings._lock_for_second_person``); this trigger keeps the
rule when a write goes around them. ``approved_by_id`` lives on the staged batch, the author on
S02's parent row, so the check reads the parent.
"""

from __future__ import annotations

from django.db import migrations

from clinic.operations.dbguards import SEARCH_PATH, sql

APPROVER_GUARD = f"""
CREATE FUNCTION clinic_imports_approver_not_preparer() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
BEGIN
    IF NEW.approved_by_id IS NOT NULL AND EXISTS (
            SELECT 1 FROM clinic_operations_importbatch
            WHERE id = NEW.importbatch_ptr_id AND created_by_id = NEW.approved_by_id) THEN
        RAISE EXCEPTION 'clinic: the person who staged an import does not approve it'
            USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_imports_approver_not_preparer
    BEFORE INSERT OR UPDATE ON clinic_imports_stagedbatch
    FOR EACH ROW EXECUTE FUNCTION clinic_imports_approver_not_preparer();
"""

DROP_APPROVER_GUARD = """
DROP TRIGGER clinic_imports_approver_not_preparer ON clinic_imports_stagedbatch;
DROP FUNCTION clinic_imports_approver_not_preparer();
"""


class Migration(migrations.Migration):
    dependencies = [("clinic_imports", "0003_restricted_rows_and_parent_guards")]

    operations = [sql(APPROVER_GUARD, DROP_APPROVER_GUARD)]
