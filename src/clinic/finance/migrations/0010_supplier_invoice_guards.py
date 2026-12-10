"""Database guards for S06's supplier invoices (S06 decision record D06-02 to D06-05).

- A posted or abandoned invoice draft never changes and no draft is deleted; its lines are
  added, changed or removed only while it is a draft.
- Posting an invoice (draft to posted) is checked here as well as in the service: the lines
  add up to the printed total exactly (zero tolerance), the obligation is the invoice's own and
  of that amount, no other standing posted invoice of the supplier has the same reference
  (under the supplier's row lock, as the service takes it), and an invoice with a charge line or
  a quantity beyond the unbilled accepted quantity has a reviewer who is not its maker.
- A match belongs to a posted supplier-invoice document, repeats its invoice line's receipt
  line, quantity and amount, the receipt line is on a posted receipt of the invoice's supplier,
  and its unbilled and over quantities are the ones the standing matches give.
- Matches and cost revisions are append-only for every role, carry the configured currency
  where they have an amount, and are inserted only while their document's period is open.
"""

from __future__ import annotations

from django.db import migrations

from clinic.operations.dbguards import SEARCH_PATH, narrow_runtime, refuse_change_trigger, sql

APPEND_ONLY = ["clinic_finance_invoicematch", "clinic_finance_costrevision"]

FUNCTIONS = f"""
CREATE FUNCTION clinic_invoice_draft_guard() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE total bigint; o clinic_finance_obligation%ROWTYPE;
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'clinic: an invoice draft is abandoned, never deleted'
            USING ERRCODE = 'restrict_violation';
    END IF;
    IF OLD.status <> 'draft' THEN
        RAISE EXCEPTION 'clinic: a % invoice does not change', OLD.status
            USING ERRCODE = 'restrict_violation';
    END IF;
    IF NEW.status = 'posted' THEN
        SELECT COALESCE(SUM(amount_minor), 0) INTO total
        FROM clinic_finance_supplierinvoiceline WHERE invoice_id = NEW.id;
        IF total <> NEW.stated_total_minor THEN
            RAISE EXCEPTION 'clinic: invoice lines % differ from its total %', total,
                NEW.stated_total_minor USING ERRCODE = 'check_violation';
        END IF;
        SELECT * INTO o FROM clinic_finance_obligation WHERE id = NEW.obligation_id;
        IF o.id IS NULL OR o.document_id <> NEW.posted_document_id
            OR o.amount_minor <> NEW.stated_total_minor OR o.kind <> 'supplier_invoice'
            OR o.counterparty_kind <> 'supplier' OR o.counterparty_id <> NEW.supplier_id THEN
            RAISE EXCEPTION 'clinic: a posted invoice owns its supplier obligation of its total'
                USING ERRCODE = 'check_violation';
        END IF;
        PERFORM 1 FROM clinic_purchasing_supplier WHERE id = NEW.supplier_id FOR UPDATE;
        IF EXISTS (
            SELECT 1 FROM clinic_finance_supplierinvoice i
            WHERE i.supplier_id = NEW.supplier_id AND i.reference_key = NEW.reference_key
                AND i.status = 'posted' AND i.id <> NEW.id
                AND NOT EXISTS (SELECT 1 FROM clinic_operations_posteddocument r
                                WHERE r.reversal_of_id = i.posted_document_id)
        ) THEN
            RAISE EXCEPTION 'clinic: supplier reference % is already posted', NEW.reference
                USING ERRCODE = 'check_violation';
        END IF;
        IF (EXISTS (SELECT 1 FROM clinic_finance_supplierinvoiceline
                    WHERE invoice_id = NEW.id AND kind = 'charge')
            OR EXISTS (SELECT 1 FROM clinic_finance_invoicematch m
                       JOIN clinic_finance_supplierinvoiceline l ON l.id = m.invoice_line_id
                       WHERE l.invoice_id = NEW.id AND m.over_quantity > 0))
            AND (NEW.reviewed_by_id IS NULL OR NEW.reviewed_by_id = NEW.created_by_id
                 OR NEW.mismatch_reason = '') THEN
            RAISE EXCEPTION 'clinic: an invoice variance is reviewed by a second person'
                USING ERRCODE = 'check_violation';
        END IF;
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_finance_supplierinvoice_guard
    BEFORE UPDATE OR DELETE ON clinic_finance_supplierinvoice
    FOR EACH ROW EXECUTE FUNCTION clinic_invoice_draft_guard();

CREATE FUNCTION clinic_invoice_line_guard() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE parent uuid; state varchar;
BEGIN
    IF TG_OP = 'DELETE' THEN parent := OLD.invoice_id; ELSE parent := NEW.invoice_id; END IF;
    SELECT status INTO state FROM clinic_finance_supplierinvoice WHERE id = parent;
    IF state IS DISTINCT FROM 'draft'
        OR (TG_OP = 'UPDATE' AND OLD.invoice_id <> NEW.invoice_id) THEN
        RAISE EXCEPTION 'clinic: the lines of a % invoice do not change', state
            USING ERRCODE = 'restrict_violation';
    END IF;
    IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_finance_supplierinvoiceline_guard
    BEFORE INSERT OR UPDATE OR DELETE ON clinic_finance_supplierinvoiceline
    FOR EACH ROW EXECUTE FUNCTION clinic_invoice_line_guard();

CREATE FUNCTION clinic_invoice_match_guard() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE l clinic_finance_supplierinvoiceline%ROWTYPE; inv clinic_finance_supplierinvoice%ROWTYPE;
    r clinic_purchasing_deliverycheckline%ROWTYPE; c clinic_purchasing_deliverycheck%ROWTYPE;
    billed numeric; unbilled numeric;
BEGIN
    SELECT * INTO l FROM clinic_finance_supplierinvoiceline WHERE id = NEW.invoice_line_id;
    SELECT * INTO inv FROM clinic_finance_supplierinvoice WHERE id = l.invoice_id;
    SELECT * INTO r FROM clinic_purchasing_deliverycheckline WHERE id = NEW.receipt_line_id;
    SELECT * INTO c FROM clinic_purchasing_deliverycheck WHERE id = r.check_document_id;
    IF l.kind <> 'receipt' OR l.receipt_line_id <> NEW.receipt_line_id
        OR l.quantity <> NEW.quantity OR l.amount_minor <> NEW.amount_minor THEN
        RAISE EXCEPTION 'clinic: a match repeats its invoice line'
            USING ERRCODE = 'check_violation';
    END IF;
    IF c.status <> 'posted' OR c.supplier_id <> inv.supplier_id
        OR EXISTS (SELECT 1 FROM clinic_operations_posteddocument d
                   WHERE d.reversal_of_id = c.posted_document_id) THEN
        RAISE EXCEPTION 'clinic: a match is to a standing receipt of the invoice''s supplier'
            USING ERRCODE = 'check_violation';
    END IF;
    SELECT COALESCE(SUM(m.quantity), 0) INTO billed FROM clinic_finance_invoicematch m
    WHERE m.receipt_line_id = NEW.receipt_line_id
        AND NOT EXISTS (SELECT 1 FROM clinic_operations_posteddocument d
                        WHERE d.reversal_of_id = m.document_id);
    unbilled := COALESCE(r.accepted_base, 0) - billed;
    IF NEW.unbilled_before <> unbilled
        OR NEW.over_quantity <> GREATEST(0, NEW.quantity - GREATEST(0, unbilled)) THEN
        RAISE EXCEPTION 'clinic: a match records the unbilled quantity % it found', unbilled
            USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.over_quantity > 0 AND (inv.reviewed_by_id IS NULL
                                   OR inv.reviewed_by_id = inv.created_by_id) THEN
        RAISE EXCEPTION 'clinic: billing beyond the accepted quantity is a reviewed variance'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_finance_invoicematch_guard
    BEFORE INSERT ON clinic_finance_invoicematch
    FOR EACH ROW EXECUTE FUNCTION clinic_invoice_match_guard();
"""

DROP_FUNCTIONS = """
DROP TRIGGER clinic_finance_invoicematch_guard ON clinic_finance_invoicematch;
DROP FUNCTION clinic_invoice_match_guard();
DROP TRIGGER clinic_finance_supplierinvoiceline_guard ON clinic_finance_supplierinvoiceline;
DROP FUNCTION clinic_invoice_line_guard();
DROP TRIGGER clinic_finance_supplierinvoice_guard ON clinic_finance_supplierinvoice;
DROP FUNCTION clinic_invoice_draft_guard();
"""


def _trigger(table: str, suffix: str, timing: str, function: str) -> tuple[str, str]:
    name = f"{table}_{suffix}"
    return (
        f"CREATE TRIGGER {name} {timing} ON {table} FOR EACH ROW EXECUTE FUNCTION {function};",
        f"DROP TRIGGER {name} ON {table};",
    )


class Migration(migrations.Migration):
    dependencies = [("clinic_finance", "0009_supplier_invoices")]
    operations = [
        *[sql(*refuse_change_trigger(table)) for table in APPEND_ONLY],
        *[narrow_runtime(table) for table in APPEND_ONLY],
        sql(FUNCTIONS, DROP_FUNCTIONS),
        *[
            sql(*_trigger(t, "currency", "BEFORE INSERT", "clinic_currency_is_configured()"))
            for t in ("clinic_finance_supplierinvoice", "clinic_finance_invoicematch")
        ],
        *[
            sql(*_trigger(t, "period", "BEFORE INSERT", "clinic_child_period_open()"))
            for t in APPEND_ONLY
        ],
        *[
            sql(
                *_trigger(
                    t,
                    "doc_type",
                    "BEFORE INSERT",
                    "clinic_s07_document_type('finance.supplier_invoice')",
                )
            )
            for t in APPEND_ONLY
        ],
    ]
