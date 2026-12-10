"""Database guards for S06's applications and supplier refunds (D06-10, D06-11).

Both tables are append-only for every role, carry the configured currency and are inserted
only while their document's period is open.

- An application belongs to a posted advance- or credit-application document matching its
  kind; its settlement is a standing settlement of its supplier whose kind matches (a payment
  or opening advance for ``advance``, a supplier credit or opening credit for ``credit``); its
  amount is exactly what its document allocated from that settlement.
- A refund belongs to a posted supplier-refund document; its obligation is that document's own
  ``supplier_refund`` obligation of its amount and supplier, settled in full from its source
  settlement by that document; the source matches its kind, and its cash account is not a
  salary-paying one.
"""

from __future__ import annotations

from django.db import migrations

from clinic.operations.dbguards import (
    SEARCH_PATH,
    narrow_runtime,
    refuse_change_trigger,
    sql,
)

APPLICATION = "clinic_finance_settlementapplication"
REFUND = "clinic_finance_supplierrefund"
TABLES = [APPLICATION, REFUND]

FUNCTIONS = f"""
CREATE FUNCTION clinic_supplier_application_guard() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE d clinic_operations_posteddocument%ROWTYPE; s clinic_finance_settlement%ROWTYPE;
    applied bigint; source varchar; expected varchar := 'finance.supplier_credit_application';
BEGIN
    IF NEW.kind = 'advance' THEN
        expected := 'finance.supplier_advance_application';
    END IF;
    SELECT * INTO d FROM clinic_operations_posteddocument WHERE id = NEW.document_id;
    IF d.purpose <> 'post' OR d.doc_type <> expected THEN
        RAISE EXCEPTION 'clinic: an application belongs to a posted application of its kind'
            USING ERRCODE = 'check_violation';
    END IF;
    SELECT * INTO s FROM clinic_finance_settlement WHERE id = NEW.settlement_id;
    source := CASE s.kind WHEN 'payment' THEN 'advance' WHEN 'supplier_credit' THEN 'credit'
        ELSE NULL END;
    IF s.kind = 'opening' THEN
        SELECT p.kind INTO source FROM clinic_finance_supplieropening p
        WHERE p.settlement_id = s.id AND p.kind IN ('advance', 'credit');
    END IF;
    IF s.counterparty_kind <> 'supplier' OR s.counterparty_id <> NEW.supplier_id
        OR source IS DISTINCT FROM NEW.kind THEN
        RAISE EXCEPTION 'clinic: an application draws on its supplier''s % ', NEW.kind
            USING ERRCODE = 'check_violation';
    END IF;
    SELECT COALESCE(SUM(amount_minor), 0) INTO applied FROM clinic_finance_allocation
    WHERE document_id = NEW.document_id AND settlement_id = NEW.settlement_id;
    IF applied <> NEW.amount_minor THEN
        RAISE EXCEPTION 'clinic: an application is what its document allocated'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER {APPLICATION}_guard BEFORE INSERT ON {APPLICATION}
    FOR EACH ROW EXECUTE FUNCTION clinic_supplier_application_guard();

CREATE FUNCTION clinic_supplier_refund_guard() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE o clinic_finance_obligation%ROWTYPE; s clinic_finance_settlement%ROWTYPE;
    settled bigint; source varchar;
BEGIN
    SELECT * INTO s FROM clinic_finance_settlement WHERE id = NEW.settlement_id;
    source := CASE s.kind WHEN 'payment' THEN 'advance' WHEN 'supplier_credit' THEN 'credit'
        ELSE NULL END;
    IF s.kind = 'opening' THEN
        SELECT p.kind INTO source FROM clinic_finance_supplieropening p
        WHERE p.settlement_id = s.id AND p.kind IN ('advance', 'credit');
    END IF;

    SELECT * INTO o FROM clinic_finance_obligation WHERE id = NEW.obligation_id;
    IF o.document_id <> NEW.document_id OR o.kind <> 'supplier_refund'
        OR o.amount_minor <> NEW.amount_minor OR o.counterparty_kind <> 'supplier'
        OR o.counterparty_id <> NEW.supplier_id THEN
        RAISE EXCEPTION 'clinic: a refund owns its supplier-refund obligation'
            USING ERRCODE = 'check_violation';
    END IF;
    SELECT COALESCE(SUM(amount_minor), 0) INTO settled FROM clinic_finance_allocation
    WHERE document_id = NEW.document_id AND settlement_id = NEW.settlement_id
        AND obligation_id = NEW.obligation_id;
    IF settled <> NEW.amount_minor OR s.counterparty_id <> NEW.supplier_id
        OR source IS DISTINCT FROM NEW.kind THEN
        RAISE EXCEPTION 'clinic: a refund is settled in full from its supplier''s %', NEW.kind
            USING ERRCODE = 'check_violation';
    END IF;
    IF EXISTS (SELECT 1 FROM clinic_finance_cashaccount
               WHERE id = NEW.cash_account_id AND pays_salaries) THEN
        RAISE EXCEPTION 'clinic: supplier money does not pass through a salary-paying account'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER {REFUND}_guard BEFORE INSERT ON {REFUND}
    FOR EACH ROW EXECUTE FUNCTION clinic_supplier_refund_guard();
"""

DROP_FUNCTIONS = f"""
DROP TRIGGER {REFUND}_guard ON {REFUND};
DROP FUNCTION clinic_supplier_refund_guard();
DROP TRIGGER {APPLICATION}_guard ON {APPLICATION};
DROP FUNCTION clinic_supplier_application_guard();
"""


def _trigger(table: str, suffix: str, function: str) -> tuple[str, str]:
    name = f"{table}_{suffix}"
    return (
        f"CREATE TRIGGER {name} BEFORE INSERT ON {table} FOR EACH ROW EXECUTE FUNCTION {function};",
        f"DROP TRIGGER {name} ON {table};",
    )


class Migration(migrations.Migration):
    dependencies = [("clinic_finance", "0013_applications_refunds")]
    operations = [
        *[sql(*refuse_change_trigger(table)) for table in TABLES],
        *[narrow_runtime(table) for table in TABLES],
        sql(FUNCTIONS, DROP_FUNCTIONS),
        *[sql(*_trigger(t, "currency", "clinic_currency_is_configured()")) for t in TABLES],
        *[sql(*_trigger(t, "period", "clinic_child_period_open()")) for t in TABLES],
        sql(*_trigger(REFUND, "doc_type", "clinic_s07_document_type('finance.supplier_refund')")),
    ]
