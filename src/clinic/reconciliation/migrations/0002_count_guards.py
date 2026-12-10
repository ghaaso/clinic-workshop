"""Database guards for counts (S05), in the S02 to S04 style.

- A count is frozen once it leaves draft (observed or cancelled): no change to a row whose
  stored status is no longer draft, and no deletion ever. Saving the observations is the last
  change made while the stored status is still draft.
- A count line changes only while its count is a draft, and never in its snapshot (batch,
  location, book quantity, whether the snapshot listed it, its number); no line is deleted. A
  line is added only to a count in progress.
- Count scopes (the cutoffs) are append-only for every role, and the runtime role loses UPDATE,
  DELETE and TRUNCATE on them; it loses DELETE and TRUNCATE on counts and count lines, keeping
  UPDATE for the draft edits and the row lock (D02-10).
"""

from __future__ import annotations

from django.db import migrations

from clinic.operations.dbguards import SEARCH_PATH, narrow_runtime, refuse_change_trigger, sql

GUARDS = f"""
CREATE FUNCTION clinic_reconciliation_count_guard() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'clinic: counts are cancelled, never deleted'
            USING ERRCODE = 'restrict_violation';
    END IF;
    IF OLD.status <> 'draft' THEN
        RAISE EXCEPTION 'clinic: an observed or cancelled count never changes'
            USING ERRCODE = 'restrict_violation';
    END IF;
    IF NEW.item_id <> OLD.item_id OR NEW.started_at <> OLD.started_at
            OR NEW.start_key <> OLD.start_key OR NEW.post_key <> OLD.post_key
            OR NEW.created_by_id <> OLD.created_by_id THEN
        RAISE EXCEPTION 'clinic: a count keeps its item, start and keys'
            USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_reconciliation_count_guard
    BEFORE UPDATE OR DELETE ON clinic_reconciliation_count
    FOR EACH ROW EXECUTE FUNCTION clinic_reconciliation_count_guard();

CREATE FUNCTION clinic_reconciliation_line_guard() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE parent_status text;
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'clinic: count lines are never deleted'
            USING ERRCODE = 'restrict_violation';
    END IF;
    SELECT status INTO parent_status FROM clinic_reconciliation_count WHERE id = NEW.count_id;
    IF parent_status IS DISTINCT FROM 'draft' THEN
        RAISE EXCEPTION 'clinic: lines of an observed or cancelled count never change'
            USING ERRCODE = 'restrict_violation';
    END IF;
    IF TG_OP = 'UPDATE' AND (NEW.count_id <> OLD.count_id OR NEW.line_no <> OLD.line_no
            OR NEW.batch_id <> OLD.batch_id OR NEW.location_id <> OLD.location_id
            OR NEW.book_quantity <> OLD.book_quantity
            OR NEW.in_snapshot <> OLD.in_snapshot) THEN
        RAISE EXCEPTION 'clinic: the snapshot of a count line never changes'
            USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_reconciliation_countline_guard
    BEFORE INSERT OR UPDATE OR DELETE ON clinic_reconciliation_countline
    FOR EACH ROW EXECUTE FUNCTION clinic_reconciliation_line_guard();
"""

DROP = """
DROP TRIGGER clinic_reconciliation_countline_guard ON clinic_reconciliation_countline;
DROP FUNCTION clinic_reconciliation_line_guard();
DROP TRIGGER clinic_reconciliation_count_guard ON clinic_reconciliation_count;
DROP FUNCTION clinic_reconciliation_count_guard();
"""


class Migration(migrations.Migration):
    dependencies = [("clinic_reconciliation", "0001_initial")]
    operations = [
        sql(GUARDS, DROP),
        sql(*refuse_change_trigger("clinic_reconciliation_countscope")),
        narrow_runtime("clinic_reconciliation_countscope"),
        narrow_runtime("clinic_reconciliation_count", keep_update=True),
        narrow_runtime("clinic_reconciliation_countline", keep_update=True),
    ]
