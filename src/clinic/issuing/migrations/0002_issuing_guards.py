"""Database guards for issuing (S04), in the S02 and S03 style.

- An issue draft and a bill-book entry draft are frozen once they leave draft: no change to a
  row whose stored status is no longer draft, no deletion ever (drafts are abandoned). The lines
  of a bill-book entry change only while it is a draft. Posting is the last change made while
  the stored status is still draft.
- Bill references, bill lines and issue-bill links are append-only for every role (a trigger)
  and the runtime role also loses UPDATE, DELETE and TRUNCATE on lines and links. Bill
  references keep UPDATE for the runtime role only because the capture at issue time locks a
  bill row FOR UPDATE; the trigger refuses the update itself (D02-10).
- Each of those rows is inserted only while its document's posting date is open (S02's
  ``clinic_child_period_open``, D02-31).
- A link never exceeds its bill line: at commit, the live links of a line sum to at most the
  line's quantity, and a link joins an issue of the line's item (deferred check).
"""

from __future__ import annotations

from django.db import migrations

from clinic.operations.dbguards import SEARCH_PATH, narrow_runtime, refuse_change_trigger, sql

DRAFT_GUARD = f"""
CREATE FUNCTION clinic_issuing_draft_guard() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'clinic: % rows are abandoned, never deleted', TG_TABLE_NAME
            USING ERRCODE = 'restrict_violation';
    END IF;
    IF OLD.status <> 'draft' THEN
        RAISE EXCEPTION 'clinic: a posted or abandoned % row never changes', TG_TABLE_NAME
            USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_issuing_issuedraft_guard
    BEFORE UPDATE OR DELETE ON clinic_issuing_issuedraft
    FOR EACH ROW EXECUTE FUNCTION clinic_issuing_draft_guard();
CREATE TRIGGER clinic_issuing_billentrydraft_guard
    BEFORE UPDATE OR DELETE ON clinic_issuing_billentrydraft
    FOR EACH ROW EXECUTE FUNCTION clinic_issuing_draft_guard();

CREATE FUNCTION clinic_issuing_entry_line_guard() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE parent_status text;
BEGIN
    IF TG_OP IN ('UPDATE', 'DELETE') THEN
        SELECT status INTO parent_status FROM clinic_issuing_billentrydraft
            WHERE id = OLD.draft_id;
        IF parent_status IS DISTINCT FROM 'draft' THEN
            RAISE EXCEPTION 'clinic: lines of a posted or abandoned bill entry never change'
                USING ERRCODE = 'restrict_violation';
        END IF;
    END IF;
    IF TG_OP IN ('INSERT', 'UPDATE') THEN
        SELECT status INTO parent_status FROM clinic_issuing_billentrydraft
            WHERE id = NEW.draft_id;
        IF parent_status IS DISTINCT FROM 'draft' THEN
            RAISE EXCEPTION 'clinic: lines of a posted or abandoned bill entry never change'
                USING ERRCODE = 'restrict_violation';
        END IF;
        RETURN NEW;
    END IF;
    RETURN OLD;
END
$$;
CREATE TRIGGER clinic_issuing_billentrydraftline_guard
    BEFORE INSERT OR UPDATE OR DELETE ON clinic_issuing_billentrydraftline
    FOR EACH ROW EXECUTE FUNCTION clinic_issuing_entry_line_guard();

CREATE FUNCTION clinic_issuing_link_check() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE line_qty numeric; line_item uuid; issue_item uuid; linked numeric;
BEGIN
    SELECT quantity, item_id INTO line_qty, line_item
        FROM clinic_issuing_billline WHERE id = NEW.bill_line_id;
    SELECT item_id INTO issue_item FROM clinic_issuing_issuedraft WHERE id = NEW.issue_id;
    IF issue_item IS DISTINCT FROM line_item THEN
        RAISE EXCEPTION 'clinic: an issue is linked only to a bill line of its own item'
            USING ERRCODE = 'check_violation';
    END IF;
    SELECT COALESCE(SUM(k.quantity), 0) INTO linked
    FROM clinic_issuing_issuebilllink k
    JOIN clinic_operations_posteddocument kd ON kd.id = k.document_id
    JOIN clinic_issuing_issuedraft i ON i.id = k.issue_id
    LEFT JOIN clinic_operations_posteddocument rev_k ON rev_k.reversal_of_id = kd.id
    LEFT JOIN clinic_operations_posteddocument rev_i ON rev_i.reversal_of_id = i.posted_document_id
    WHERE k.bill_line_id = NEW.bill_line_id AND rev_k.id IS NULL AND rev_i.id IS NULL;
    IF linked > line_qty THEN
        RAISE EXCEPTION 'clinic: bill line % is linked beyond its quantity', NEW.bill_line_id
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NULL;
END
$$;
CREATE CONSTRAINT TRIGGER clinic_issuing_issuebilllink_check
    AFTER INSERT ON clinic_issuing_issuebilllink
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION clinic_issuing_link_check();

CREATE TRIGGER clinic_issuing_billreference_period
    BEFORE INSERT ON clinic_issuing_billreference
    FOR EACH ROW EXECUTE FUNCTION clinic_child_period_open();
CREATE TRIGGER clinic_issuing_billline_period
    BEFORE INSERT ON clinic_issuing_billline
    FOR EACH ROW EXECUTE FUNCTION clinic_child_period_open();
CREATE TRIGGER clinic_issuing_issuebilllink_period
    BEFORE INSERT ON clinic_issuing_issuebilllink
    FOR EACH ROW EXECUTE FUNCTION clinic_child_period_open();
"""

DROP = """
DROP TRIGGER clinic_issuing_issuebilllink_period ON clinic_issuing_issuebilllink;
DROP TRIGGER clinic_issuing_billline_period ON clinic_issuing_billline;
DROP TRIGGER clinic_issuing_billreference_period ON clinic_issuing_billreference;
DROP TRIGGER clinic_issuing_issuebilllink_check ON clinic_issuing_issuebilllink;
DROP FUNCTION clinic_issuing_link_check();
DROP TRIGGER clinic_issuing_billentrydraftline_guard ON clinic_issuing_billentrydraftline;
DROP FUNCTION clinic_issuing_entry_line_guard();
DROP TRIGGER clinic_issuing_billentrydraft_guard ON clinic_issuing_billentrydraft;
DROP TRIGGER clinic_issuing_issuedraft_guard ON clinic_issuing_issuedraft;
DROP FUNCTION clinic_issuing_draft_guard();
"""

APPEND_ONLY = (
    "clinic_issuing_billreference",
    "clinic_issuing_billline",
    "clinic_issuing_issuebilllink",
)


class Migration(migrations.Migration):
    dependencies = [("clinic_issuing", "0001_initial")]
    operations = [
        sql(DRAFT_GUARD, DROP),
        *[sql(*refuse_change_trigger(table)) for table in APPEND_ONLY],
        narrow_runtime("clinic_issuing_billreference", keep_update=True),
        narrow_runtime("clinic_issuing_billline"),
        narrow_runtime("clinic_issuing_issuebilllink"),
    ]
