"""The count gate at database level (kernel follow-up, G05-24, S05 proposal 13).

``clinic_movement_sequence`` (inventory 0005) already locks the movement's scope row; it now
also refuses the insert while that scope carries a gate (an S05 count in progress), so a writer
that goes around ``ledger.lock_scopes`` cannot post into an open count either. The ledger's own
refusal (COUNT_IN_PROGRESS) still comes first for every service; this is the backstop.

The function is replaced in place; the reverse puts the 0005 body back unchanged.
"""

from __future__ import annotations

from django.db import migrations

from clinic.operations.dbguards import SEARCH_PATH, sql

_HEAD = f"""
CREATE OR REPLACE FUNCTION clinic_movement_sequence() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE scope_row clinic_inventory_stockscope%ROWTYPE;
DECLARE batch_item uuid;
BEGIN
    SELECT * INTO scope_row FROM clinic_inventory_stockscope
    WHERE id = NEW.scope_id FOR UPDATE;
"""

_GATE = """
    IF scope_row.gate_reference IS NOT NULL THEN
        RAISE EXCEPTION 'clinic: scope % is gated by count %; nothing posts into it',
            NEW.scope_id, scope_row.gate_reference USING ERRCODE = 'check_violation';
    END IF;
"""

_TAIL = """
    -- FOR SHARE: an uncommitted change of the batch's item finishes first (G02-05).
    SELECT item_id INTO batch_item FROM clinic_inventory_batch
    WHERE id = NEW.batch_id FOR SHARE;
    IF scope_row.item_id <> NEW.item_id OR scope_row.location_id <> NEW.location_id
            OR batch_item <> NEW.item_id THEN
        RAISE EXCEPTION 'clinic: a movement belongs to its own scope and batch item'
            USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.sequence <> scope_row.last_sequence THEN
        RAISE EXCEPTION 'clinic: movement sequence % is not the scope''s next (%)',
            NEW.sequence, scope_row.last_sequence USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;
"""

GATED = _HEAD + _GATE + _TAIL
UNGATED = _HEAD + _TAIL


class Migration(migrations.Migration):
    dependencies = [("clinic_inventory", "0006_review_guards")]
    operations = [sql(GATED, UNGATED)]
