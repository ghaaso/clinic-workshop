"""Database guards for S06's supplier credits and opening balances (D06-07, D06-08).

- A credit row is append-only for every role, carries the configured currency, is inserted
  only while its document's period is open and only by a supplier-credit document; its
  settlement is that document's own ``supplier_credit`` settlement of its amount for its
  supplier, and (under the supplier's row lock, as the service takes it) no other standing
  credit of the supplier has the same reference.
- An opening draft is never deleted and never changes once posted or abandoned. Posting it
  (draft to posted) is checked here as well: a reviewer who is not its maker, an obligation
  (payable) or settlement (advance, credit) of kind ``opening`` that is its document's own, of
  its amount and supplier; and, under the supplier's row lock, one cutoff per supplier, one
  aggregate or detailed items per kind (never both), and no detailed payable twice.
"""

from __future__ import annotations

from django.db import migrations

from clinic.operations.dbguards import SEARCH_PATH, narrow_runtime, refuse_change_trigger, sql

CREDIT = "clinic_finance_suppliercredit"
OPENING = "clinic_finance_supplieropening"

FUNCTIONS = f"""
CREATE FUNCTION clinic_supplier_credit_guard() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE s clinic_finance_settlement%ROWTYPE;
BEGIN
    SELECT * INTO s FROM clinic_finance_settlement WHERE id = NEW.settlement_id;
    IF s.document_id <> NEW.document_id OR s.kind <> 'supplier_credit'
        OR s.amount_minor <> NEW.amount_minor OR s.counterparty_kind <> 'supplier'
        OR s.counterparty_id <> NEW.supplier_id THEN
        RAISE EXCEPTION 'clinic: a credit owns its supplier-credit settlement of its amount'
            USING ERRCODE = 'check_violation';
    END IF;
    PERFORM 1 FROM clinic_purchasing_supplier WHERE id = NEW.supplier_id FOR UPDATE;
    IF EXISTS (
        SELECT 1 FROM {CREDIT} c
        WHERE c.supplier_id = NEW.supplier_id AND c.reference_key = NEW.reference_key
            AND NOT EXISTS (SELECT 1 FROM clinic_operations_posteddocument r
                            WHERE r.reversal_of_id = c.document_id)
    ) THEN
        RAISE EXCEPTION 'clinic: supplier credit % is already recorded', NEW.reference
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER {CREDIT}_guard BEFORE INSERT ON {CREDIT}
    FOR EACH ROW EXECUTE FUNCTION clinic_supplier_credit_guard();

CREATE FUNCTION clinic_supplier_opening_guard() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE o clinic_finance_obligation%ROWTYPE; s clinic_finance_settlement%ROWTYPE;
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'clinic: an opening draft is abandoned, never deleted'
            USING ERRCODE = 'restrict_violation';
    END IF;
    IF OLD.status <> 'draft' THEN
        RAISE EXCEPTION 'clinic: a % opening does not change', OLD.status
            USING ERRCODE = 'restrict_violation';
    END IF;
    IF NEW.status = 'posted' THEN
        IF NEW.kind = 'payable' THEN
            SELECT * INTO o FROM clinic_finance_obligation WHERE id = NEW.obligation_id;
            IF o.id IS NULL OR o.document_id <> NEW.posted_document_id OR o.kind <> 'opening'
                OR o.amount_minor <> NEW.amount_minor OR o.counterparty_kind <> 'supplier'
                OR o.counterparty_id <> NEW.supplier_id THEN
                RAISE EXCEPTION 'clinic: a payable opening owns its opening obligation'
                    USING ERRCODE = 'check_violation';
            END IF;
        ELSE
            SELECT * INTO s FROM clinic_finance_settlement WHERE id = NEW.settlement_id;
            IF s.id IS NULL OR s.document_id <> NEW.posted_document_id OR s.kind <> 'opening'
                OR s.amount_minor <> NEW.amount_minor OR s.counterparty_kind <> 'supplier'
                OR s.counterparty_id <> NEW.supplier_id THEN
                RAISE EXCEPTION 'clinic: an advance or credit opening owns its settlement'
                    USING ERRCODE = 'check_violation';
            END IF;
        END IF;
        PERFORM 1 FROM clinic_purchasing_supplier WHERE id = NEW.supplier_id FOR UPDATE;
        IF EXISTS (
            SELECT 1 FROM {OPENING} p
            WHERE p.supplier_id = NEW.supplier_id AND p.status = 'posted' AND p.id <> NEW.id
                AND NOT EXISTS (SELECT 1 FROM clinic_operations_posteddocument r
                                WHERE r.reversal_of_id = p.posted_document_id)
                AND (p.cutoff_date <> NEW.cutoff_date
                     OR (p.kind = NEW.kind AND (p.basis = 'aggregate' OR NEW.basis = 'aggregate'))
                     OR (p.kind = NEW.kind AND NEW.basis = 'detailed' AND NEW.kind = 'payable'
                         AND p.reference_key = NEW.reference_key))
        ) THEN
            RAISE EXCEPTION 'clinic: supplier openings overlap or differ in cutoff'
                USING ERRCODE = 'check_violation';
        END IF;
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER {OPENING}_guard BEFORE UPDATE OR DELETE ON {OPENING}
    FOR EACH ROW EXECUTE FUNCTION clinic_supplier_opening_guard();
"""

DROP_FUNCTIONS = f"""
DROP TRIGGER {OPENING}_guard ON {OPENING};
DROP FUNCTION clinic_supplier_opening_guard();
DROP TRIGGER {CREDIT}_guard ON {CREDIT};
DROP FUNCTION clinic_supplier_credit_guard();
"""


def _trigger(table: str, suffix: str, function: str) -> tuple[str, str]:
    name = f"{table}_{suffix}"
    return (
        f"CREATE TRIGGER {name} BEFORE INSERT ON {table} FOR EACH ROW EXECUTE FUNCTION {function};",
        f"DROP TRIGGER {name} ON {table};",
    )


class Migration(migrations.Migration):
    dependencies = [("clinic_finance", "0011_supplier_credits_openings")]
    operations = [
        sql(*refuse_change_trigger(CREDIT)),
        narrow_runtime(CREDIT),
        sql(FUNCTIONS, DROP_FUNCTIONS),
        sql(*_trigger(CREDIT, "currency", "clinic_currency_is_configured()")),
        sql(*_trigger(OPENING, "currency", "clinic_currency_is_configured()")),
        sql(*_trigger(CREDIT, "period", "clinic_child_period_open()")),
        sql(*_trigger(CREDIT, "doc_type", "clinic_s07_document_type('finance.supplier_credit')")),
    ]
