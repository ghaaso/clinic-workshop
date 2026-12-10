"""Issue-bill links, checked at commit (review round 1, finding 10): besides 0002's item and
quantity checks, a link joins only a posted issue for dispensing (never non-sale use) to a line
of an ordinary bill (never a missing-medicine bill). The services refused these already; the
database now refuses them for every caller. The check is deferred, so a capture at issue time,
which links before the issue is marked posted in the same transaction, passes."""

from __future__ import annotations

from django.db import migrations

from clinic.operations.dbguards import SEARCH_PATH, sql

FORWARD = f"""
CREATE OR REPLACE FUNCTION clinic_issuing_link_check() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE line_qty numeric; line_item uuid; issue_item uuid; linked numeric;
DECLARE line_type text; issue_status text; issue_purpose text; issue_reason text;
BEGIN
    SELECT l.quantity, l.item_id, b.bill_type INTO line_qty, line_item, line_type
        FROM clinic_issuing_billline l
        JOIN clinic_issuing_billreference b ON b.id = l.bill_id
        WHERE l.id = NEW.bill_line_id;
    SELECT item_id, status, purpose, pending_reason
        INTO issue_item, issue_status, issue_purpose, issue_reason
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
    IF linked > line_qty THEN
        RAISE EXCEPTION 'clinic: bill line % is linked beyond its quantity', NEW.bill_line_id
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NULL;
END
$$;
"""

BACKWARD = f"""
CREATE OR REPLACE FUNCTION clinic_issuing_link_check() RETURNS trigger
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
"""


class Migration(migrations.Migration):
    dependencies = [("clinic_issuing", "0002_issuing_guards")]
    operations = [sql(FORWARD, BACKWARD)]
