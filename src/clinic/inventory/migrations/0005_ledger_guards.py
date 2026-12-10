"""Database guards for the stock ledger (S02).

Immutable rows: movements and layer allocations are append-only (runtime grants revoked and a
trigger for every role). Layers may change only ``remaining``; scopes only their sequence and
gate fields, the sequence never going back; balances only their quantity and last sequence.
None of them is deleted.

Sequence under lock: a movement insert locks its scope row and must carry exactly the scope's
current ``last_sequence`` (the ledger raises the scope's sequence first), for the scope's own
item and location and a batch of that item.

Deferred checks at commit (constraint triggers, DEFERRABLE INITIALLY DEFERRED):
- each movement equals the layer it created minus its allocations;
- each touched holding's balance equals the sum of its movements and of its layers'
  remainders, and each layer's remainder equals its original minus its allocations.
"""

from __future__ import annotations

from django.db import migrations

from clinic.operations.dbguards import (
    SEARCH_PATH,
    grant_execute,
    narrow_runtime,
    refuse_change_trigger,
    sql,
)

APPEND_ONLY = ["clinic_inventory_stockmovement", "clinic_inventory_layerallocation"]

GUARDS = f"""
CREATE FUNCTION clinic_layer_guard() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
BEGIN
    IF TG_OP = 'DELETE' OR NEW.id <> OLD.id OR NEW.created_by_id <> OLD.created_by_id
            OR NEW.batch_id <> OLD.batch_id OR NEW.location_id <> OLD.location_id
            OR NEW.original <> OLD.original OR NEW.unit_cost IS DISTINCT FROM OLD.unit_cost
            OR NEW.origin_date <> OLD.origin_date OR NEW.origin_sequence <> OLD.origin_sequence
            OR NEW.parent_id IS DISTINCT FROM OLD.parent_id THEN
        RAISE EXCEPTION 'clinic: only a layer''s remaining quantity changes'
            USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_inventory_stocklayer_guard
    BEFORE UPDATE OR DELETE ON clinic_inventory_stocklayer
    FOR EACH ROW EXECUTE FUNCTION clinic_layer_guard();

CREATE FUNCTION clinic_scope_guard() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
BEGIN
    IF TG_OP = 'DELETE' OR NEW.id <> OLD.id OR NEW.item_id <> OLD.item_id
            OR NEW.location_id <> OLD.location_id OR NEW.last_sequence < OLD.last_sequence THEN
        RAISE EXCEPTION 'clinic: a stock scope keeps its identity and its sequence only grows'
            USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_inventory_stockscope_guard
    BEFORE UPDATE OR DELETE ON clinic_inventory_stockscope
    FOR EACH ROW EXECUTE FUNCTION clinic_scope_guard();

CREATE FUNCTION clinic_balance_guard() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
BEGIN
    IF TG_OP = 'DELETE' OR NEW.id <> OLD.id OR NEW.scope_id <> OLD.scope_id
            OR NEW.batch_id <> OLD.batch_id OR NEW.location_id <> OLD.location_id
            OR NEW.last_sequence < OLD.last_sequence THEN
        RAISE EXCEPTION 'clinic: a stock balance keeps its identity'
            USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_inventory_stockbalance_guard
    BEFORE UPDATE OR DELETE ON clinic_inventory_stockbalance
    FOR EACH ROW EXECUTE FUNCTION clinic_balance_guard();

CREATE FUNCTION clinic_movement_sequence() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE scope_row clinic_inventory_stockscope%ROWTYPE;
DECLARE batch_item uuid;
BEGIN
    SELECT * INTO scope_row FROM clinic_inventory_stockscope
    WHERE id = NEW.scope_id FOR UPDATE;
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
CREATE TRIGGER clinic_inventory_stockmovement_sequence
    BEFORE INSERT ON clinic_inventory_stockmovement
    FOR EACH ROW EXECUTE FUNCTION clinic_movement_sequence();

CREATE FUNCTION clinic_check_holding(p_batch uuid, p_location uuid) RETURNS void
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE booked numeric; moved numeric; layered numeric; bad uuid;
BEGIN
    SELECT quantity INTO booked FROM clinic_inventory_stockbalance
    WHERE batch_id = p_batch AND location_id = p_location;
    SELECT COALESCE(SUM(delta), 0) INTO moved FROM clinic_inventory_stockmovement
    WHERE batch_id = p_batch AND location_id = p_location;
    SELECT COALESCE(SUM(remaining), 0) INTO layered FROM clinic_inventory_stocklayer
    WHERE batch_id = p_batch AND location_id = p_location;
    IF COALESCE(booked, 0) <> moved OR moved <> layered THEN
        RAISE EXCEPTION 'clinic: holding balance %, movements %, layers % disagree',
            booked, moved, layered USING ERRCODE = 'check_violation';
    END IF;
    SELECT y.id INTO bad FROM clinic_inventory_stocklayer y
    WHERE y.batch_id = p_batch AND y.location_id = p_location
      AND y.remaining <> y.original - COALESCE(
          (SELECT SUM(a.quantity) FROM clinic_inventory_layerallocation a
           WHERE a.layer_id = y.id), 0)
    LIMIT 1;
    IF bad IS NOT NULL THEN
        RAISE EXCEPTION 'clinic: layer % remaining disagrees with its allocations', bad
            USING ERRCODE = 'check_violation';
    END IF;
END
$$;

CREATE FUNCTION clinic_movement_deferred() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE created numeric; taken numeric;
BEGIN
    SELECT COALESCE(SUM(original), 0) INTO created FROM clinic_inventory_stocklayer
    WHERE created_by_id = NEW.id;
    SELECT COALESCE(SUM(quantity), 0) INTO taken FROM clinic_inventory_layerallocation
    WHERE movement_id = NEW.id;
    IF NEW.delta <> created - taken THEN
        RAISE EXCEPTION 'clinic: movement % of % does not match its layer % and allocations %',
            NEW.id, NEW.delta, created, taken USING ERRCODE = 'check_violation';
    END IF;
    PERFORM clinic_check_holding(NEW.batch_id, NEW.location_id);
    RETURN NULL;
END
$$;
CREATE CONSTRAINT TRIGGER clinic_inventory_stockmovement_deferred
    AFTER INSERT ON clinic_inventory_stockmovement
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION clinic_movement_deferred();

CREATE FUNCTION clinic_holding_deferred() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
BEGIN
    PERFORM clinic_check_holding(NEW.batch_id, NEW.location_id);
    RETURN NULL;
END
$$;
CREATE CONSTRAINT TRIGGER clinic_inventory_stocklayer_deferred
    AFTER INSERT OR UPDATE ON clinic_inventory_stocklayer
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION clinic_holding_deferred();
CREATE CONSTRAINT TRIGGER clinic_inventory_stockbalance_deferred
    AFTER INSERT OR UPDATE ON clinic_inventory_stockbalance
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION clinic_holding_deferred();
"""

DROP_GUARDS = """
DROP TRIGGER clinic_inventory_stockbalance_deferred ON clinic_inventory_stockbalance;
DROP TRIGGER clinic_inventory_stocklayer_deferred ON clinic_inventory_stocklayer;
DROP FUNCTION clinic_holding_deferred();
DROP TRIGGER clinic_inventory_stockmovement_deferred ON clinic_inventory_stockmovement;
DROP FUNCTION clinic_movement_deferred();
DROP FUNCTION clinic_check_holding(uuid, uuid);
DROP TRIGGER clinic_inventory_stockmovement_sequence ON clinic_inventory_stockmovement;
DROP FUNCTION clinic_movement_sequence();
DROP TRIGGER clinic_inventory_stockbalance_guard ON clinic_inventory_stockbalance;
DROP FUNCTION clinic_balance_guard();
DROP TRIGGER clinic_inventory_stockscope_guard ON clinic_inventory_stockscope;
DROP FUNCTION clinic_scope_guard();
DROP TRIGGER clinic_inventory_stocklayer_guard ON clinic_inventory_stocklayer;
DROP FUNCTION clinic_layer_guard();
"""


class Migration(migrations.Migration):
    dependencies = [
        ("clinic_inventory", "0004_stock_ledger"),
        ("clinic_operations", "0004_posting_guards"),
    ]
    operations = [
        *[sql(*refuse_change_trigger(table)) for table in APPEND_ONLY],
        *[narrow_runtime(table) for table in APPEND_ONLY],
        narrow_runtime("clinic_inventory_stocklayer", keep_update=True),
        narrow_runtime("clinic_inventory_stockscope", keep_update=True),
        narrow_runtime("clinic_inventory_stockbalance", keep_update=True),
        sql(GUARDS, DROP_GUARDS),
        grant_execute("clinic_check_holding(uuid, uuid)"),
    ]
