"""The stock cutoff guard follows the end of the cutoff day (root gate round 1, GC-01).

S10 now posts a stock opening only after its cutoff day has ended and records the opening
count as observed at the last instant of that day. The trigger refuses, as the services do, a
stock movement of the medicine under any other document whose event (the document's, or its
original's for a reversal) is at or before that observation, or whose posting or source date
is on or before the cutoff date. It does not repeat the services' draft rule (a draft made at
or before the observation): the draft is marked posted only after its movements are written,
so the row it would read is not yet there. It takes no lock of its own: every movement is
written by the ledger after it has locked the movement's scope, which S10 locks for every
counted location of the medicine before it checks that the opening is the first record.
"""

from __future__ import annotations

from django.db import migrations

from clinic.operations.dbguards import SEARCH_PATH, sql

BODY = """
CREATE OR REPLACE FUNCTION clinic_imports_stock_cutoff() RETURNS trigger
LANGUAGE plpgsql {search_path} AS $$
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
    IF event {event_op} observed OR d.posting_date {date_op} cutoff
        OR d.source_date {date_op} cutoff THEN
        RAISE EXCEPTION 'clinic: the opening stock of this medicine already contains %', event
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;
"""

END_OF_DAY = BODY.format(search_path=SEARCH_PATH, event_op="<=", date_op="<=")
# Migration 0007's rule, restored on reversal.
BEFORE_OBSERVATION = BODY.format(search_path=SEARCH_PATH, event_op="<", date_op="<")


class Migration(migrations.Migration):
    dependencies = [("clinic_imports", "0007_stock_cutoff_guards")]

    operations = [sql(END_OF_DAY, BEFORE_OBSERVATION)]
