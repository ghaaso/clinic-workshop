"""Guards added after the S02 refutation review (review round 1, R3 and R9).

- A row that belongs to a posted document (movement, journal, obligation, settlement,
  allocation) may be inserted only while that document's posting date is in the open period:
  ``clinic_child_period_open`` reads the period-control row FOR SHARE, like the document insert
  trigger. The inventory and finance migrations attach it to their tables, and add their own
  functions for the rows that reach their document through a parent (journal lines, layers,
  layer allocations; root gate G02-01). A document dependency is checked through its
  dependent document here.
- A reversal document has the shape the reversal command gives it: purpose ``reverse``, source
  ``document`` equal to the reversed document, the reversed document is an original
  (``post``) of the same classification (G02-16); an original has no reversal link.
- The rows of a posted or abandoned import never change and none are added (root gate
  G02-05; operations 0004 already froze the batch row itself).
- The single period-control row is created here, so no posting inserts it: an
  ``INSERT ... ON CONFLICT`` on every posting waited for a close in flight by itself and hid
  whether the FOR SHARE reads serialize postings with a close (root gate G02-06).
"""

from __future__ import annotations

from django.db import migrations

from clinic.operations.dbguards import SEARCH_PATH, sql

FUNCTIONS = f"""
CREATE FUNCTION clinic_child_period_open() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE booked date; boundary date;
BEGIN
    SELECT posting_date INTO booked FROM clinic_operations_posteddocument
    WHERE id = NEW.document_id;
    SELECT closed_through INTO boundary
    FROM clinic_operations_periodcontrol WHERE singleton FOR SHARE;
    IF boundary IS NOT NULL AND booked <= boundary THEN
        RAISE EXCEPTION 'clinic: document dated % is in the period closed through %',
            booked, boundary USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;

CREATE FUNCTION clinic_dependency_period_open() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE booked date; boundary date;
BEGIN
    SELECT posting_date INTO booked FROM clinic_operations_posteddocument
    WHERE id = NEW.dependent_id;
    SELECT closed_through INTO boundary
    FROM clinic_operations_periodcontrol WHERE singleton FOR SHARE;
    IF boundary IS NOT NULL AND booked <= boundary THEN
        RAISE EXCEPTION 'clinic: document dated % is in the period closed through %',
            booked, boundary USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_operations_documentdependency_period
    BEFORE INSERT ON clinic_operations_documentdependency
    FOR EACH ROW EXECUTE FUNCTION clinic_dependency_period_open();

CREATE FUNCTION clinic_import_row_settled() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE state text;
BEGIN
    SELECT status INTO state FROM clinic_operations_importbatch
    WHERE id = CASE WHEN TG_OP = 'DELETE' THEN OLD.batch_id ELSE NEW.batch_id END FOR SHARE;
    IF state IN ('posted', 'abandoned') OR (TG_OP = 'UPDATE' AND NEW.batch_id <> OLD.batch_id)
    THEN
        RAISE EXCEPTION 'clinic: the rows of a posted or abandoned import do not change'
            USING ERRCODE = 'restrict_violation';
    END IF;
    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_operations_importrow_settled
    BEFORE INSERT OR UPDATE OR DELETE ON clinic_operations_importrow
    FOR EACH ROW EXECUTE FUNCTION clinic_import_row_settled();

CREATE FUNCTION clinic_document_reversal_shape() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE target_purpose text; target_class text;
BEGIN
    IF NEW.reversal_of_id IS NULL THEN
        IF NEW.purpose <> 'post' THEN
            RAISE EXCEPTION 'clinic: a reversal names the document it reverses'
                USING ERRCODE = 'check_violation';
        END IF;
        RETURN NEW;
    END IF;
    SELECT purpose, classification INTO target_purpose, target_class
    FROM clinic_operations_posteddocument WHERE id = NEW.reversal_of_id;
    IF NEW.purpose <> 'reverse' OR NEW.source_kind <> 'document'
            OR NEW.source_id <> NEW.reversal_of_id OR target_purpose <> 'post'
            OR NEW.classification <> target_class THEN
        RAISE EXCEPTION 'clinic: a reversal reverses one original document'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_operations_posteddocument_reversal
    BEFORE INSERT ON clinic_operations_posteddocument
    FOR EACH ROW EXECUTE FUNCTION clinic_document_reversal_shape();
"""

DROP_FUNCTIONS = """
DROP TRIGGER clinic_operations_posteddocument_reversal ON clinic_operations_posteddocument;
DROP FUNCTION clinic_document_reversal_shape();
DROP TRIGGER clinic_operations_documentdependency_period
    ON clinic_operations_documentdependency;
DROP FUNCTION clinic_dependency_period_open();
DROP FUNCTION clinic_child_period_open();
DROP TRIGGER clinic_operations_importrow_settled ON clinic_operations_importrow;
DROP FUNCTION clinic_import_row_settled();
"""


SEED_PERIOD_CONTROL = (
    "INSERT INTO clinic_operations_periodcontrol (singleton, closed_through) "
    "VALUES (true, NULL) ON CONFLICT DO NOTHING;"
)


class Migration(migrations.Migration):
    dependencies = [("clinic_operations", "0004_posting_guards")]
    operations = [
        sql(FUNCTIONS, DROP_FUNCTIONS),
        sql(SEED_PERIOD_CONTROL, migrations.RunSQL.noop),
    ]
