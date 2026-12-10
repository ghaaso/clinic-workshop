"""Ledger rows are added to a posted document only by the command that opened it (kernel
follow-up, G02-21 and staging-rig finding F-S02-1).

``Posting.require_own`` keeps every ledger call on the documents its command opened, but the
runtime role could append rows by raw SQL to a document committed earlier: a balanced pair of
journal lines, a whole journal, a stock movement with its layer. A document is open while its
command runs; the command's operation record (written in the same transaction, after the body)
closes it. So an insert into one of the ledger tables below is refused once an operation record
exists under the key of the document the row belongs to (directly, or through its movement or
journal). Operation records are append-only for the runtime role (operations 0004), so a
committed document stays closed to any insert whose snapshot sees its record; a document a
command has just opened has no record yet. The check reads committed data: a REPEATABLE READ
snapshot taken before the command committed, or an insert under a document whose command is
still running in another transaction, is not refused here (kernel review round 2, P3-2).

What this is: defence in depth against a code path that bypasses ``require_own`` and against
raw SQL appending to committed documents. What it is not: a boundary against the runtime role
itself, which can still insert a whole new document with its own rows and never write its
record, and can still write the rows of other tables that carry a document reference (the
typed modules' own rows), which this trigger does not cover.

The trigger is named ``<table>_within_command`` so it fires after the table's own
``<table>_*`` BEFORE INSERT guards (PostgreSQL fires them in name order), and an insert those
refuse keeps their message. Guards that other modules name differently may sort before or after
it: on journal lines the imports cutoff guard ``clinic_imports_cash_line_cutoff`` fires after
this one, so a raw line on a committed document inside a cash-opening cutoff gets this message
instead of the cutoff's (both refuse; root gate KF-04).
"""

from __future__ import annotations

from django.db import migrations

from clinic.operations.dbguards import SEARCH_PATH, sql

# Tables whose rows name their document directly, through a stock movement, or through a
# journal. The dependency's own document is its dependent.
DIRECT = (
    "clinic_inventory_stockmovement",
    "clinic_finance_journal",
    "clinic_finance_obligation",
    "clinic_finance_settlement",
    "clinic_finance_allocation",
)
TABLES = (
    *DIRECT,
    "clinic_inventory_stocklayer",
    "clinic_inventory_layerallocation",
    "clinic_finance_journalline",
    "clinic_operations_documentdependency",
)

_DIRECT_LIST = ", ".join(f"'{table}'" for table in DIRECT)

FUNCTION = f"""
CREATE FUNCTION clinic_row_within_its_command() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE doc uuid; op_key uuid;
BEGIN
    IF TG_TABLE_NAME IN ({_DIRECT_LIST}) THEN
        doc := NEW.document_id;
    ELSIF TG_TABLE_NAME = 'clinic_inventory_stocklayer' THEN
        SELECT document_id INTO doc FROM clinic_inventory_stockmovement
        WHERE id = NEW.created_by_id;
    ELSIF TG_TABLE_NAME = 'clinic_inventory_layerallocation' THEN
        SELECT document_id INTO doc FROM clinic_inventory_stockmovement
        WHERE id = NEW.movement_id;
    ELSIF TG_TABLE_NAME = 'clinic_finance_journalline' THEN
        SELECT document_id INTO doc FROM clinic_finance_journal WHERE id = NEW.journal_id;
    ELSIF TG_TABLE_NAME = 'clinic_operations_documentdependency' THEN
        doc := NEW.dependent_id;
    ELSE
        RAISE EXCEPTION 'clinic: clinic_row_within_its_command is not for %', TG_TABLE_NAME;
    END IF;
    SELECT operation_key INTO op_key FROM clinic_operations_posteddocument WHERE id = doc;
    -- A missing parent is left to the foreign keys.
    IF op_key IS NOT NULL AND EXISTS (
            SELECT 1 FROM clinic_operations_operationrecord r WHERE r.key = op_key) THEN
        RAISE EXCEPTION 'clinic: document % was committed by an earlier command; % rows are '
            'added only by the command that opened it', doc, TG_TABLE_NAME
            USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END
$$;
"""

TRIGGERS = "\n".join(
    f"CREATE TRIGGER {table}_within_command BEFORE INSERT ON {table}\n"
    "    FOR EACH ROW EXECUTE FUNCTION clinic_row_within_its_command();"
    for table in TABLES
)
DROP_TRIGGERS = "\n".join(f"DROP TRIGGER {table}_within_command ON {table};" for table in TABLES)


class Migration(migrations.Migration):
    dependencies = [
        ("clinic_operations", "0005_review_guards"),
        ("clinic_inventory", "0007_movement_gate"),
        ("clinic_finance", "0022_pay_reduction"),
    ]
    operations = [
        sql(FUNCTION, "DROP FUNCTION clinic_row_within_its_command();"),
        sql(TRIGGERS, DROP_TRIGGERS),
    ]
