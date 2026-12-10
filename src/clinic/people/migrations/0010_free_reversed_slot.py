"""S08 gate G08-01: a fully reversed original frees its source and its period (D08-07).

The two partial unique indexes of migration 0003 counted a reversed original, so an accrual
posted for the wrong person and reversed could never be redone. Reversal is calculated (a
reversal document names the original), which a partial index cannot see, so the indexes are
replaced by an insert trigger: among originals that are drafts, or postings whose document was
not reversed, one per source key and one per employee, period and type. Two inserts of one
source or one period queue on transaction advisory locks (always source, then period), so the
second sees the first once it commits. Only originals are checked; corrections share their
original's slot. The source and period of a draft never change (migration 0004).
"""

from __future__ import annotations

from django.db import migrations

from clinic.operations.dbguards import SEARCH_PATH, sql

SLOT = f"""
CREATE FUNCTION clinic_people_accrual_slot() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
BEGIN
    IF NEW.corrects_id IS NOT NULL THEN
        RETURN NEW;
    END IF;
    PERFORM pg_advisory_xact_lock(
        hashtextextended('clinic_people_accrual_source:' || NEW.source_key, 0));
    PERFORM pg_advisory_xact_lock(
        hashtextextended('clinic_people_accrual_period:' || NEW.period_id::text || ':'
                         || NEW.accrual_type, 0));
    IF EXISTS (
        SELECT 1 FROM clinic_people_payaccrual a
        WHERE a.corrects_id IS NULL AND a.id <> NEW.id AND a.status <> 'abandoned'
          AND (a.source_key = NEW.source_key
               OR (a.period_id = NEW.period_id AND a.accrual_type = NEW.accrual_type))
          AND NOT (a.status = 'posted' AND EXISTS (
              SELECT 1 FROM clinic_operations_posteddocument r
              WHERE r.reversal_of_id = a.posted_document_id))) THEN
        RAISE EXCEPTION 'clinic: one standing pay accrual per source and per period'
            USING ERRCODE = 'unique_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_people_accrual_slot BEFORE INSERT ON clinic_people_payaccrual
    FOR EACH ROW EXECUTE FUNCTION clinic_people_accrual_slot();
"""

SLOT_BEFORE = """
DROP TRIGGER clinic_people_accrual_slot ON clinic_people_payaccrual;
DROP FUNCTION clinic_people_accrual_slot();
"""


class Migration(migrations.Migration):
    dependencies = [("clinic_people", "0009_not_own_pay")]

    operations = [
        migrations.RemoveConstraint(model_name="payaccrual", name="people_accrual_one_per_source"),
        migrations.RemoveConstraint(model_name="payaccrual", name="people_accrual_one_per_period"),
        sql(SLOT, SLOT_BEFORE),
    ]
