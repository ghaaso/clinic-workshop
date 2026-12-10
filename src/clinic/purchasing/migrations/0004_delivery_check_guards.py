"""A delivery check is frozen once it leaves draft, and so are its lines.

A posted check is the source of its receipt (maker, verifier, quantities, batches, rejections);
an abandoned one is kept with its reason. For every role: no change to a check whose stored
status is no longer draft, no deletion of any check (drafts are abandoned, not deleted), and no
insert, change or deletion of a line whose check is not a draft. Posting itself is the last
change made while the stored status is still draft.
"""

from __future__ import annotations

from django.db import migrations

from clinic.operations.dbguards import SEARCH_PATH, sql

GUARD = f"""
CREATE FUNCTION clinic_delivery_check_guard() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'clinic: a delivery check is abandoned, never deleted'
            USING ERRCODE = 'restrict_violation';
    END IF;
    IF OLD.status <> 'draft' THEN
        RAISE EXCEPTION 'clinic: a posted or abandoned delivery check never changes'
            USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_purchasing_deliverycheck_guard
    BEFORE UPDATE OR DELETE ON clinic_purchasing_deliverycheck
    FOR EACH ROW EXECUTE FUNCTION clinic_delivery_check_guard();

CREATE FUNCTION clinic_delivery_line_guard() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE
    parent_status text;
BEGIN
    IF TG_OP IN ('UPDATE', 'DELETE') THEN
        SELECT status INTO parent_status FROM clinic_purchasing_deliverycheck
            WHERE id = OLD.check_document_id;
        IF parent_status IS DISTINCT FROM 'draft' THEN
            RAISE EXCEPTION 'clinic: lines of a posted or abandoned delivery check never change'
                USING ERRCODE = 'restrict_violation';
        END IF;
    END IF;
    IF TG_OP IN ('INSERT', 'UPDATE') THEN
        SELECT status INTO parent_status FROM clinic_purchasing_deliverycheck
            WHERE id = NEW.check_document_id;
        IF parent_status IS DISTINCT FROM 'draft' THEN
            RAISE EXCEPTION 'clinic: lines of a posted or abandoned delivery check never change'
                USING ERRCODE = 'restrict_violation';
        END IF;
        RETURN NEW;
    END IF;
    RETURN OLD;
END
$$;
CREATE TRIGGER clinic_purchasing_deliverycheckline_guard
    BEFORE INSERT OR UPDATE OR DELETE ON clinic_purchasing_deliverycheckline
    FOR EACH ROW EXECUTE FUNCTION clinic_delivery_line_guard();
"""

DROP = """
DROP TRIGGER clinic_purchasing_deliverycheckline_guard ON clinic_purchasing_deliverycheckline;
DROP FUNCTION clinic_delivery_line_guard();
DROP TRIGGER clinic_purchasing_deliverycheck_guard ON clinic_purchasing_deliverycheck;
DROP FUNCTION clinic_delivery_check_guard();
"""


class Migration(migrations.Migration):
    dependencies = [("clinic_purchasing", "0003_delivery_check")]
    operations = [sql(GUARD, DROP)]
