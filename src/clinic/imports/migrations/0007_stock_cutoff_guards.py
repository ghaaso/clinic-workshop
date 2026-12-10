"""Opening cutoff guard for stock (wave board G10-20; decisions D10-40, D04-31, D03-24, D05-32).

A standing stock opening (S10's ``StockOpening`` whose document is not reversed) is the
medicine's shelf as its opening count observed it. The services refuse, under the item's scope
locks, a later stock posting of the medicine whose event happened before that observation,
whose draft was made at or before it, or whose posting or source date is before the cutoff
date: S05 would otherwise make the opening count stale. This trigger keeps the event and date
rules when a write goes around the services, including the generic reversal (whose event is its
original's): a stock movement of the medicine under any other document whose event (the
document's, or its original's for a reversal) is before the observation, or whose posting or
source date is before the cutoff date, is refused. The draft rule stays in the services: the
draft is marked posted only after its movements are written.

Every stock movement is written by the ledger after it has locked the movement's scope, which
S10 locks for every counted location of the medicine before it checks that the opening is the
first record, so the trigger reads without a lock of its own.
"""

from __future__ import annotations

from django.db import migrations

from clinic.operations.dbguards import SEARCH_PATH, sql

STOCK_CUTOFF = f"""
CREATE FUNCTION clinic_imports_stock_cutoff() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE opened uuid; cutoff date; observed timestamptz;
    d clinic_operations_posteddocument%ROWTYPE; event timestamptz;
BEGIN
    SELECT s.document_id, s.cutoff_date, c.observed_at INTO opened, cutoff, observed
    FROM clinic_imports_stockopening s
    JOIN clinic_reconciliation_count c ON c.id = s.count_id
    WHERE s.item_id = NEW.item_id
        AND NOT EXISTS (SELECT 1 FROM clinic_operations_posteddocument x
                        WHERE x.reversal_of_id = s.document_id);
    IF opened IS NULL OR opened = NEW.document_id THEN
        RETURN NEW;
    END IF;
    SELECT * INTO d FROM clinic_operations_posteddocument WHERE id = NEW.document_id;
    event := d.occurred_at;
    IF d.reversal_of_id IS NOT NULL THEN
        SELECT occurred_at INTO event FROM clinic_operations_posteddocument
        WHERE id = d.reversal_of_id;
    END IF;
    IF event < observed OR d.posting_date < cutoff OR d.source_date < cutoff THEN
        RAISE EXCEPTION 'clinic: the opening stock of this medicine already contains %', event
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_imports_stock_cutoff
    BEFORE INSERT ON clinic_inventory_stockmovement
    FOR EACH ROW EXECUTE FUNCTION clinic_imports_stock_cutoff();
"""

DROP_STOCK_CUTOFF = """
DROP TRIGGER clinic_imports_stock_cutoff ON clinic_inventory_stockmovement;
DROP FUNCTION clinic_imports_stock_cutoff();
"""


class Migration(migrations.Migration):
    dependencies = [("clinic_imports", "0006_pay_cutoff_guards")]

    operations = [sql(STOCK_CUTOFF, DROP_STOCK_CUTOFF)]
