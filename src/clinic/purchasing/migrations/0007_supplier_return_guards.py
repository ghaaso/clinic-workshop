"""Database guards for S06's supplier returns (S06 decision record D06-12, D06-13).

- Returns and return lines are append-only for every role (the runtime keeps UPDATE on return
  lines only so a settlement link can lock its line FOR UPDATE; a trigger refuses the update).
- A return belongs to a posted supplier-return document whose period is open.
- A return line is its return document's own ``return`` movement of minus its quantity, of
  the layer's batch at the layer's location, taking exactly that quantity from exactly that
  layer; its receipt line is on a posted receipt of the return's supplier, the one the layer
  descends from, and its delivery date is that receipt's. The return period it records is the
  one the supplier's confirmed policy in force on the delivery date gives (or none), and
  ``within_period`` compares the dispatch date with that deadline.
"""

from __future__ import annotations

from django.db import migrations

from clinic.operations.dbguards import SEARCH_PATH, narrow_runtime, refuse_change_trigger, sql

RETURN = "clinic_purchasing_supplierreturn"
LINE = "clinic_purchasing_supplierreturnline"

FUNCTIONS = f"""
CREATE FUNCTION clinic_supplier_return_line_guard() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE r {RETURN}%ROWTYPE; m clinic_inventory_stockmovement%ROWTYPE;
    layer clinic_inventory_stocklayer%ROWTYPE; root clinic_inventory_stocklayer%ROWTYPE;
    root_move clinic_inventory_stockmovement%ROWTYPE;
    rl clinic_purchasing_deliverycheckline%ROWTYPE;
    c clinic_purchasing_deliverycheck%ROWTYPE; p clinic_purchasing_returnpolicyversion%ROWTYPE;
    taken numeric; rows integer;
BEGIN
    SELECT * INTO r FROM {RETURN} WHERE id = NEW.supplier_return_id;
    SELECT * INTO m FROM clinic_inventory_stockmovement WHERE id = NEW.movement_id;
    SELECT * INTO layer FROM clinic_inventory_stocklayer WHERE id = NEW.layer_id;
    IF m.document_id <> r.document_id OR m.kind <> 'return' OR m.delta <> -NEW.quantity
        OR m.batch_id <> layer.batch_id OR m.location_id <> layer.location_id THEN
        RAISE EXCEPTION 'clinic: a return line is its document''s return movement of the layer'
            USING ERRCODE = 'check_violation';
    END IF;
    SELECT COUNT(*), COALESCE(SUM(quantity), 0) INTO rows, taken
    FROM clinic_inventory_layerallocation WHERE movement_id = m.id;
    IF rows <> 1 OR taken <> NEW.quantity OR NOT EXISTS (
        SELECT 1 FROM clinic_inventory_layerallocation
        WHERE movement_id = m.id AND layer_id = NEW.layer_id) THEN
        RAISE EXCEPTION 'clinic: a return line takes its quantity from its own layer'
            USING ERRCODE = 'check_violation';
    END IF;
    root := layer;
    WHILE root.parent_id IS NOT NULL LOOP
        SELECT * INTO root FROM clinic_inventory_stocklayer WHERE id = root.parent_id;
    END LOOP;
    SELECT * INTO root_move FROM clinic_inventory_stockmovement WHERE id = root.created_by_id;
    SELECT * INTO rl FROM clinic_purchasing_deliverycheckline WHERE id = NEW.receipt_line_id;
    SELECT * INTO c FROM clinic_purchasing_deliverycheck WHERE id = rl.check_document_id;
    IF root_move.kind <> 'receipt' OR c.status <> 'posted'
        OR c.posted_document_id <> root_move.document_id OR rl.line_no <> root_move.line_no
        OR c.supplier_id <> r.supplier_id OR NEW.delivery_date <> c.delivery_date THEN
        RAISE EXCEPTION 'clinic: a return line names the supplier''s receipt of its layer'
            USING ERRCODE = 'check_violation';
    END IF;
    SELECT * INTO p FROM clinic_purchasing_returnpolicyversion
    WHERE supplier_id = r.supplier_id AND effective_from <= c.delivery_date
    ORDER BY effective_from DESC, version DESC LIMIT 1;
    IF p.id IS NOT NULL AND p.status = 'confirmed' THEN
        IF NEW.policy_id IS DISTINCT FROM p.id
            OR NEW.deadline IS DISTINCT FROM c.delivery_date + p.duration_days
            OR NEW.within_period IS DISTINCT FROM (r.dispatch_date <= NEW.deadline) THEN
            RAISE EXCEPTION 'clinic: a return line records its confirmed return period'
                USING ERRCODE = 'check_violation';
        END IF;
    ELSIF NEW.policy_id IS NOT NULL THEN
        RAISE EXCEPTION 'clinic: the return policy was unknown on the delivery date'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER {LINE}_guard BEFORE INSERT ON {LINE}
    FOR EACH ROW EXECUTE FUNCTION clinic_supplier_return_line_guard();
"""

DROP_FUNCTIONS = f"""
DROP TRIGGER {LINE}_guard ON {LINE};
DROP FUNCTION clinic_supplier_return_line_guard();
"""


def _trigger(table: str, suffix: str, function: str) -> tuple[str, str]:
    name = f"{table}_{suffix}"
    return (
        f"CREATE TRIGGER {name} BEFORE INSERT ON {table} FOR EACH ROW EXECUTE FUNCTION {function};",
        f"DROP TRIGGER {name} ON {table};",
    )


class Migration(migrations.Migration):
    dependencies = [
        ("clinic_finance", "0005_cash_guards"),
        ("clinic_purchasing", "0006_supplier_returns"),
    ]
    operations = [
        sql(*refuse_change_trigger(RETURN)),
        sql(*refuse_change_trigger(LINE)),
        narrow_runtime(RETURN),
        narrow_runtime(LINE, keep_update=True),
        sql(FUNCTIONS, DROP_FUNCTIONS),
        sql(*_trigger(RETURN, "period", "clinic_child_period_open()")),
        sql(
            *_trigger(RETURN, "doc_type", "clinic_s07_document_type('purchasing.supplier_return')")
        ),
    ]
