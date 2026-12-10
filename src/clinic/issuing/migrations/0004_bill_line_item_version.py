"""Bill-entry lines and issue-bill links (S04 root gate round 1).

- A bill-entry draft line keeps the item version its base quantity was worked out under;
  recording refuses the line if the item changed since (G04-01).
- The deferred link check also refuses a second live link for one issue and a link whose
  quantity is not the issue's whole quantity, and it serializes on advisory locks per line and
  per issue, so two links committed concurrently cannot both pass on counts that do not see
  each other (G04-07). Namespaces 2042 and 2043 next to the service's 2041.
"""

from __future__ import annotations

import importlib

from django.db import migrations, models

from clinic.operations.dbguards import SEARCH_PATH, sql

FORWARD = f"""
CREATE OR REPLACE FUNCTION clinic_issuing_link_check() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE line_qty numeric; line_item uuid; issue_item uuid; linked numeric;
DECLARE line_type text; issue_status text; issue_purpose text; issue_reason text;
DECLARE issue_qty numeric; issue_links integer;
BEGIN
    -- One check at a time per line and per issue: the counts below are read after the lock, so
    -- a concurrent link committed meanwhile is seen (READ COMMITTED takes a new snapshot per
    -- statement), whether or not its writer took the service's advisory lock.
    PERFORM pg_advisory_xact_lock(2042, hashtext(NEW.bill_line_id::text));
    PERFORM pg_advisory_xact_lock(2043, hashtext(NEW.issue_id::text));
    SELECT l.quantity, l.item_id, b.bill_type INTO line_qty, line_item, line_type
        FROM clinic_issuing_billline l
        JOIN clinic_issuing_billreference b ON b.id = l.bill_id
        WHERE l.id = NEW.bill_line_id;
    SELECT item_id, status, purpose, pending_reason, quantity_base
        INTO issue_item, issue_status, issue_purpose, issue_reason, issue_qty
        FROM clinic_issuing_issuedraft WHERE id = NEW.issue_id;
    IF issue_item IS DISTINCT FROM line_item THEN
        RAISE EXCEPTION 'clinic: an issue is linked only to a bill line of its own item'
            USING ERRCODE = 'check_violation';
    END IF;
    IF line_type IS DISTINCT FROM 'ordinary' THEN
        RAISE EXCEPTION 'clinic: a missing-medicine bill line is never linked to an issue'
            USING ERRCODE = 'check_violation';
    END IF;
    IF issue_status IS DISTINCT FROM 'posted' OR issue_purpose IS DISTINCT FROM 'dispense'
            OR issue_reason = 'non_sale' THEN
        RAISE EXCEPTION 'clinic: only a posted dispensed issue is linked to a bill line'
            USING ERRCODE = 'check_violation';
    END IF;
    SELECT COALESCE(SUM(k.quantity), 0) INTO linked
    FROM clinic_issuing_issuebilllink k
    JOIN clinic_operations_posteddocument kd ON kd.id = k.document_id
    JOIN clinic_issuing_issuedraft i ON i.id = k.issue_id
    LEFT JOIN clinic_operations_posteddocument rev_k ON rev_k.reversal_of_id = kd.id
    LEFT JOIN clinic_operations_posteddocument rev_i ON rev_i.reversal_of_id = i.posted_document_id
    WHERE k.bill_line_id = NEW.bill_line_id AND rev_k.id IS NULL AND rev_i.id IS NULL;
    IF NEW.quantity IS DISTINCT FROM issue_qty THEN
        RAISE EXCEPTION 'clinic: a link carries the whole quantity of its issue'
            USING ERRCODE = 'check_violation';
    END IF;
    SELECT COUNT(*) INTO issue_links
    FROM clinic_issuing_issuebilllink k
    LEFT JOIN clinic_operations_posteddocument rev_k ON rev_k.reversal_of_id = k.document_id
    WHERE k.issue_id = NEW.issue_id AND rev_k.id IS NULL;
    IF issue_links > 1 THEN
        RAISE EXCEPTION 'clinic: issue % already has a live bill link', NEW.issue_id
            USING ERRCODE = 'check_violation';
    END IF;
    IF linked > line_qty THEN
        RAISE EXCEPTION 'clinic: bill line % is linked beyond its quantity', NEW.bill_line_id
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NULL;
END
$$;
"""

# The previous function, from migration 0003.
BACKWARD = importlib.import_module("clinic.issuing.migrations.0003_link_guards").FORWARD


class Migration(migrations.Migration):
    dependencies = [("clinic_issuing", "0003_link_guards")]
    operations = [
        migrations.AddField(
            model_name="billentrydraftline",
            name="item_version",
            field=models.PositiveIntegerField(default=0),
        ),
        sql(FORWARD, BACKWARD),
    ]
