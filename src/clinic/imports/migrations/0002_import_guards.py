"""S10 guards: originals, mappings, the source map and the openings never change; a staged
batch and its rows are fixed once submitted, and never change once posted or abandoned.

- Append-only (a trigger refuses every UPDATE and DELETE; the runtime role loses DELETE, and
  UPDATE except where it must lock rows): source files, column mappings (kept UPDATE for the
  version lock), the source-to-new-id map, the stock, cash and pay openings and the cutovers.
- A staged batch keeps its target, mapping, file and cutoff for life; once approved its sheet
  and approval never change; once posted or abandoned (S02's status) nothing changes.
- A staged row keeps its source identity and raw hash for life, and changes only while its
  batch is a draft that is staged or validated (S02 guards the parent row once posted).
"""

from __future__ import annotations

from django.db import migrations

from clinic.operations.dbguards import SEARCH_PATH, narrow_runtime, refuse_change_trigger, sql

APPEND_ONLY = (
    "clinic_imports_sourcefile",
    "clinic_imports_columnmapping",
    "clinic_imports_sourceidentity",
    "clinic_imports_stockopening",
    "clinic_imports_cashopening",
    "clinic_imports_payopening",
    "clinic_imports_cutover",
)

BATCH_GUARD = f"""
CREATE FUNCTION clinic_imports_batch_fixed() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE state text;
BEGIN
    SELECT status INTO state FROM clinic_operations_importbatch
    WHERE id = OLD.importbatch_ptr_id;
    IF TG_OP = 'DELETE' OR state IN ('posted', 'abandoned') THEN
        RAISE EXCEPTION 'clinic: a posted or abandoned import does not change'
            USING ERRCODE = 'restrict_violation';
    END IF;
    IF NEW.importbatch_ptr_id <> OLD.importbatch_ptr_id OR NEW.target <> OLD.target
            OR NEW.mapping_id <> OLD.mapping_id OR NEW.source_file_id <> OLD.source_file_id
            OR NEW.cutoff_date <> OLD.cutoff_date THEN
        RAISE EXCEPTION 'clinic: a staged batch keeps its file, mapping and cutoff'
            USING ERRCODE = 'restrict_violation';
    END IF;
    IF OLD.stage = 'approved' AND (NEW.stage <> 'approved' OR NEW.sheet <> OLD.sheet
            OR NEW.approved_by_id <> OLD.approved_by_id
            OR NEW.approval_document_id <> OLD.approval_document_id) THEN
        RAISE EXCEPTION 'clinic: an approved import keeps its signed sheet'
            USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_imports_stagedbatch_fixed
    BEFORE UPDATE OR DELETE ON clinic_imports_stagedbatch
    FOR EACH ROW EXECUTE FUNCTION clinic_imports_batch_fixed();

CREATE FUNCTION clinic_imports_row_fixed() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE state text; step text;
BEGIN
    SELECT b.status, s.stage INTO state, step
    FROM clinic_operations_importrow r
    JOIN clinic_operations_importbatch b ON b.id = r.batch_id
    JOIN clinic_imports_stagedbatch s ON s.importbatch_ptr_id = b.id
    WHERE r.id = OLD.importrow_ptr_id;
    IF TG_OP = 'DELETE' OR state IN ('posted', 'abandoned')
            OR step NOT IN ('staged', 'validated') THEN
        RAISE EXCEPTION 'clinic: the rows of a submitted, posted or abandoned import do not change'
            USING ERRCODE = 'restrict_violation';
    END IF;
    IF NEW.importrow_ptr_id <> OLD.importrow_ptr_id OR NEW.row_sha256 <> OLD.row_sha256
            OR NEW.source_id <> OLD.source_id THEN
        RAISE EXCEPTION 'clinic: a staged row keeps its source identity'
            USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_imports_stagedrow_fixed
    BEFORE UPDATE OR DELETE ON clinic_imports_stagedrow
    FOR EACH ROW EXECUTE FUNCTION clinic_imports_row_fixed();
"""

DROP_BATCH_GUARD = """
DROP TRIGGER clinic_imports_stagedrow_fixed ON clinic_imports_stagedrow;
DROP FUNCTION clinic_imports_row_fixed();
DROP TRIGGER clinic_imports_stagedbatch_fixed ON clinic_imports_stagedbatch;
DROP FUNCTION clinic_imports_batch_fixed();
"""


class Migration(migrations.Migration):
    dependencies = [("clinic_imports", "0001_initial")]

    operations = [
        *(sql(*refuse_change_trigger(table)) for table in APPEND_ONLY),
        *(
            narrow_runtime(table, keep_update=table == "clinic_imports_columnmapping")
            for table in APPEND_ONLY
        ),
        sql(BATCH_GUARD, DROP_BATCH_GUARD),
    ]
