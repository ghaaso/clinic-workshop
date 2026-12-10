"""Stock guards added after the S02 refutation review (review round 1, R2 and R3).

- A layer allocation inserted on its own is checked at commit: its movement still equals the
  layer it created less its allocations, and the layer's holding still agrees (R2). The same
  movement check runs when a layer is inserted, so a layer attached later to an old movement
  is caught too. ``clinic_check_movement`` is a read-and-raise helper, granted to the runtime
  role because the trigger functions call it.
- A movement may be inserted only while its document's posting date is open (R3), and so may
  a layer or a layer allocation, through the movement that created or consumed it (root gate
  G02-01: otherwise a layer and an allocation added under a closed-period movement, with the
  remainder lowered to match, rewrite that period's consumption and cost while every equation
  still holds).
- A batch keeps its item once it has a stock movement (root gate G02-05): its movements and
  balances live in the old item's scopes. The movement insert reads the batch FOR SHARE
  (inventory 0005), so a concurrent change of the item and a first movement serialize.
"""

from __future__ import annotations

from django.db import migrations

from clinic.operations.dbguards import SEARCH_PATH, grant_execute, sql

FUNCTIONS = f"""
CREATE FUNCTION clinic_check_movement(p_movement uuid) RETURNS void
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE moved numeric; created numeric; taken numeric;
BEGIN
    SELECT delta INTO moved FROM clinic_inventory_stockmovement WHERE id = p_movement;
    SELECT COALESCE(SUM(original), 0) INTO created FROM clinic_inventory_stocklayer
    WHERE created_by_id = p_movement;
    SELECT COALESCE(SUM(quantity), 0) INTO taken FROM clinic_inventory_layerallocation
    WHERE movement_id = p_movement;
    IF moved IS NULL OR moved <> created - taken THEN
        RAISE EXCEPTION 'clinic: movement % of % does not match its layer % and allocations %',
            p_movement, moved, created, taken USING ERRCODE = 'check_violation';
    END IF;
END
$$;

CREATE FUNCTION clinic_allocation_rows_deferred() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE layer_batch uuid; layer_location uuid;
BEGIN
    IF TG_TABLE_NAME = 'clinic_inventory_layerallocation' THEN
        PERFORM clinic_check_movement(NEW.movement_id);
        SELECT batch_id, location_id INTO layer_batch, layer_location
        FROM clinic_inventory_stocklayer WHERE id = NEW.layer_id;
        PERFORM clinic_check_holding(layer_batch, layer_location);
    ELSE
        PERFORM clinic_check_movement(NEW.created_by_id);
    END IF;
    RETURN NULL;
END
$$;
CREATE CONSTRAINT TRIGGER clinic_inventory_layerallocation_deferred
    AFTER INSERT ON clinic_inventory_layerallocation
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION clinic_allocation_rows_deferred();
CREATE CONSTRAINT TRIGGER clinic_inventory_stocklayer_movement
    AFTER INSERT ON clinic_inventory_stocklayer
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION clinic_allocation_rows_deferred();

CREATE TRIGGER clinic_inventory_stockmovement_period
    BEFORE INSERT ON clinic_inventory_stockmovement
    FOR EACH ROW EXECUTE FUNCTION clinic_child_period_open();

CREATE FUNCTION clinic_batch_item_fixed() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
BEGIN
    IF NEW.item_id IS DISTINCT FROM OLD.item_id AND EXISTS (
            SELECT 1 FROM clinic_inventory_stockmovement WHERE batch_id = OLD.id) THEN
        RAISE EXCEPTION 'clinic: a batch with stock movements keeps its item'
            USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_inventory_batch_item_fixed
    BEFORE UPDATE ON clinic_inventory_batch
    FOR EACH ROW EXECUTE FUNCTION clinic_batch_item_fixed();

CREATE FUNCTION clinic_stock_row_period_open() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE moved uuid; booked date; boundary date;
BEGIN
    IF TG_TABLE_NAME = 'clinic_inventory_stocklayer' THEN
        moved := NEW.created_by_id;
    ELSE
        moved := NEW.movement_id;
    END IF;
    SELECT d.posting_date INTO booked
    FROM clinic_inventory_stockmovement m
    JOIN clinic_operations_posteddocument d ON d.id = m.document_id
    WHERE m.id = moved;
    SELECT closed_through INTO boundary
    FROM clinic_operations_periodcontrol WHERE singleton FOR SHARE;
    IF boundary IS NOT NULL AND booked <= boundary THEN
        RAISE EXCEPTION 'clinic: document dated % is in the period closed through %',
            booked, boundary USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_inventory_stocklayer_period
    BEFORE INSERT ON clinic_inventory_stocklayer
    FOR EACH ROW EXECUTE FUNCTION clinic_stock_row_period_open();
CREATE TRIGGER clinic_inventory_layerallocation_period
    BEFORE INSERT ON clinic_inventory_layerallocation
    FOR EACH ROW EXECUTE FUNCTION clinic_stock_row_period_open();
"""

DROP_FUNCTIONS = """
DROP TRIGGER clinic_inventory_layerallocation_period ON clinic_inventory_layerallocation;
DROP TRIGGER clinic_inventory_stocklayer_period ON clinic_inventory_stocklayer;
DROP FUNCTION clinic_stock_row_period_open();
DROP TRIGGER clinic_inventory_batch_item_fixed ON clinic_inventory_batch;
DROP FUNCTION clinic_batch_item_fixed();
DROP TRIGGER clinic_inventory_stockmovement_period ON clinic_inventory_stockmovement;
DROP TRIGGER clinic_inventory_stocklayer_movement ON clinic_inventory_stocklayer;
DROP TRIGGER clinic_inventory_layerallocation_deferred ON clinic_inventory_layerallocation;
DROP FUNCTION clinic_allocation_rows_deferred();
DROP FUNCTION clinic_check_movement(uuid);
"""


class Migration(migrations.Migration):
    dependencies = [
        ("clinic_inventory", "0005_ledger_guards"),
        ("clinic_operations", "0005_review_guards"),
    ]
    operations = [sql(FUNCTIONS, DROP_FUNCTIONS), grant_execute("clinic_check_movement(uuid)")]
