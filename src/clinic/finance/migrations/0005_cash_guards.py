"""Database guards for S07's cash records (S07 decision record D07-03 to D07-16).

- Append-only: every S07 table refuses UPDATE and DELETE by trigger for every role; the runtime
  role loses UPDATE, DELETE and TRUNCATE, except on cash closes, which keep the UPDATE grant
  only so a review or a correction can lock them (as S02's obligations).
- One currency (G00-08) on every amount, and every row that belongs to a posted document is
  inserted only while that document's posting date is open (``clinic_child_period_open``).
- Each typed row belongs to a document of its own type, posted (not a reversal).
- A cash account wraps a ledger account of category cash; an expense category books into an
  operating-expense account.
- No registered cash account's recorded balance goes below zero: a deferred check at commit,
  after locking the account row, so two concurrent payments cannot both pass (D07-04).
- A cash close's expected amount equals the posted journal's balance of the account through the
  cutoff, read under the account's lock (D07-13): the stored figure ties to the journal.
- External references: a reference (source and normalized key) is received once among receipts
  and classifications that are not reversed, and an expense reference once per payee; both are
  serialized by an advisory lock on the reference (namespace 2007, as the service takes it).
- A close's reviewer is not the person who recorded it; a correction needs a reviewed close,
  goes in the variance's direction and never beyond it (all under the close's lock).
"""

from __future__ import annotations

from django.db import migrations

from clinic.operations.dbguards import (
    SEARCH_PATH,
    narrow_runtime,
    refuse_change_trigger,
    sql,
)

APPEND_ONLY = [
    "clinic_finance_cashaccount",
    "clinic_finance_payee",
    "clinic_finance_expensecategory",
    "clinic_finance_expense",
    "clinic_finance_payment",
    "clinic_finance_cashreceipt",
    "clinic_finance_receiptclassification",
    "clinic_finance_cashtransfer",
    "clinic_finance_cashclosereview",
    "clinic_finance_cashcorrection",
]
LOCKABLE = ["clinic_finance_cashclose"]
CURRENCY_TABLES = [
    "clinic_finance_expense",
    "clinic_finance_payment",
    "clinic_finance_cashreceipt",
    "clinic_finance_cashtransfer",
    "clinic_finance_cashclose",
    "clinic_finance_cashcorrection",
]
# Table and the document type its rows belong to.
DOCUMENT_TYPES = {
    "clinic_finance_expense": "finance.expense",
    "clinic_finance_payment": "finance.payment",
    "clinic_finance_cashreceipt": "finance.cash_receipt",
    "clinic_finance_receiptclassification": "finance.receipt_classification",
    "clinic_finance_cashtransfer": "finance.cash_transfer",
    "clinic_finance_cashclose": "finance.cash_close",
    "clinic_finance_cashclosereview": "finance.cash_close_review",
    "clinic_finance_cashcorrection": "finance.cash_correction",
}

FUNCTIONS = f"""
CREATE FUNCTION clinic_s07_document_type() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE d clinic_operations_posteddocument%ROWTYPE;
BEGIN
    SELECT * INTO d FROM clinic_operations_posteddocument WHERE id = NEW.document_id;
    IF d.doc_type IS DISTINCT FROM TG_ARGV[0] OR d.purpose <> 'post' THEN
        RAISE EXCEPTION 'clinic: a % row belongs to a posted % document', TG_TABLE_NAME,
            TG_ARGV[0] USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;

CREATE FUNCTION clinic_account_category_is() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE found varchar; account_id uuid;
BEGIN
    IF TG_TABLE_NAME = 'clinic_finance_cashaccount' THEN
        account_id := NEW.account_id;
    ELSE
        account_id := NEW.expense_account_id;
    END IF;
    SELECT category INTO found FROM clinic_finance_account WHERE id = account_id;
    IF found IS DISTINCT FROM TG_ARGV[0] THEN
        RAISE EXCEPTION 'clinic: % needs an account of category %', TG_TABLE_NAME, TG_ARGV[0]
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_finance_cashaccount_category
    BEFORE INSERT ON clinic_finance_cashaccount
    FOR EACH ROW EXECUTE FUNCTION clinic_account_category_is('cash');
CREATE TRIGGER clinic_finance_expensecategory_category
    BEFORE INSERT ON clinic_finance_expensecategory
    FOR EACH ROW EXECUTE FUNCTION clinic_account_category_is('operating_expense');

CREATE FUNCTION clinic_cash_not_negative() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE balance numeric;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM clinic_finance_cashaccount WHERE account_id = NEW.account_id)
    THEN
        RETURN NULL;
    END IF;
    PERFORM 1 FROM clinic_finance_account WHERE id = NEW.account_id FOR UPDATE;
    SELECT COALESCE(SUM(debit_minor - credit_minor), 0) INTO balance
    FROM clinic_finance_journalline WHERE account_id = NEW.account_id;
    IF balance < 0 THEN
        RAISE EXCEPTION 'clinic: cash account % would hold %', NEW.account_id, balance
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NULL;
END
$$;
CREATE CONSTRAINT TRIGGER clinic_finance_journalline_cash_not_negative
    AFTER INSERT ON clinic_finance_journalline
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW WHEN (NEW.credit_minor > 0)
    EXECUTE FUNCTION clinic_cash_not_negative();

CREATE FUNCTION clinic_close_expected() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE ledger_account uuid; balance numeric;
BEGIN
    SELECT account_id INTO ledger_account FROM clinic_finance_cashaccount
    WHERE id = NEW.cash_account_id;
    PERFORM 1 FROM clinic_finance_account WHERE id = ledger_account FOR UPDATE;
    SELECT COALESCE(SUM(l.debit_minor - l.credit_minor), 0) INTO balance
    FROM clinic_finance_journalline l
    JOIN clinic_finance_journal j ON j.id = l.journal_id
    WHERE l.account_id = ledger_account AND j.posting_date <= NEW.cutoff_date;
    IF balance <> NEW.expected_minor THEN
        RAISE EXCEPTION 'clinic: expected cash % differs from the posted journal (%)',
            NEW.expected_minor, balance USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_finance_cashclose_expected
    BEFORE INSERT ON clinic_finance_cashclose
    FOR EACH ROW EXECUTE FUNCTION clinic_close_expected();

CREATE FUNCTION clinic_reference_once() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE taken boolean;
BEGIN
    IF NEW.reference_key = '' THEN
        RETURN NEW;
    END IF;
    IF TG_TABLE_NAME = 'clinic_finance_expense' THEN
        PERFORM pg_advisory_xact_lock(2007, hashtext('expense:' || NEW.payee_id::text || ':'
            || NEW.reference_key));
        SELECT EXISTS (
            SELECT 1 FROM clinic_finance_expense e
            WHERE e.payee_id = NEW.payee_id AND e.reference_key = NEW.reference_key
            AND NOT EXISTS (SELECT 1 FROM clinic_operations_posteddocument r
                            WHERE r.reversal_of_id = e.document_id)
        ) INTO taken;
    ELSE
        PERFORM pg_advisory_xact_lock(2007, hashtext('receipt:' || NEW.reference_source || ':'
            || NEW.reference_key));
        SELECT EXISTS (
            SELECT 1 FROM clinic_finance_cashreceipt c
            WHERE c.reference_source = NEW.reference_source
            AND c.reference_key = NEW.reference_key
            AND NOT EXISTS (SELECT 1 FROM clinic_operations_posteddocument r
                            WHERE r.reversal_of_id = c.document_id)
        ) OR EXISTS (
            SELECT 1 FROM clinic_finance_receiptclassification k
            JOIN clinic_finance_cashreceipt c ON c.id = k.receipt_id
            WHERE k.reference_source = NEW.reference_source
            AND k.reference_key = NEW.reference_key
            AND NOT EXISTS (SELECT 1 FROM clinic_operations_posteddocument r
                            WHERE r.reversal_of_id IN (k.document_id, c.document_id))
        ) INTO taken;
    END IF;
    IF taken THEN
        RAISE EXCEPTION 'clinic: reference % was already recorded', NEW.reference_key
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_finance_expense_reference
    BEFORE INSERT ON clinic_finance_expense
    FOR EACH ROW EXECUTE FUNCTION clinic_reference_once();
CREATE TRIGGER clinic_finance_cashreceipt_reference
    BEFORE INSERT ON clinic_finance_cashreceipt
    FOR EACH ROW EXECUTE FUNCTION clinic_reference_once();
CREATE TRIGGER clinic_finance_receiptclassification_reference
    BEFORE INSERT ON clinic_finance_receiptclassification
    FOR EACH ROW EXECUTE FUNCTION clinic_reference_once();

CREATE FUNCTION clinic_close_reviewer() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE maker uuid; reviewer uuid;
BEGIN
    SELECT d.posted_by_id INTO maker FROM clinic_finance_cashclose c
    JOIN clinic_operations_posteddocument d ON d.id = c.document_id
    WHERE c.id = NEW.close_id FOR SHARE OF c;
    SELECT posted_by_id INTO reviewer FROM clinic_operations_posteddocument
    WHERE id = NEW.document_id;
    IF maker = reviewer THEN
        RAISE EXCEPTION 'clinic: the person who recorded a cash close does not review it'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_finance_cashclosereview_reviewer
    BEFORE INSERT ON clinic_finance_cashclosereview
    FOR EACH ROW EXECUTE FUNCTION clinic_close_reviewer();

CREATE FUNCTION clinic_correction_within() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE c clinic_finance_cashclose%ROWTYPE; corrected numeric;
BEGIN
    SELECT * INTO c FROM clinic_finance_cashclose WHERE id = NEW.close_id FOR UPDATE;
    IF NEW.cash_account_id <> c.cash_account_id THEN
        RAISE EXCEPTION 'clinic: a correction corrects its close''s account'
            USING ERRCODE = 'check_violation';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM clinic_finance_cashclosereview WHERE close_id = c.id) THEN
        RAISE EXCEPTION 'clinic: a cash close is reviewed before it is corrected'
            USING ERRCODE = 'check_violation';
    END IF;
    SELECT COALESCE(SUM(x.amount_minor), 0) + NEW.amount_minor INTO corrected
    FROM clinic_finance_cashcorrection x
    WHERE x.close_id = c.id AND NOT EXISTS (
        SELECT 1 FROM clinic_operations_posteddocument r WHERE r.reversal_of_id = x.document_id);
    IF sign(NEW.amount_minor) <> sign(c.variance_minor) OR abs(corrected) > abs(c.variance_minor)
    THEN
        RAISE EXCEPTION 'clinic: corrections of close % would total % of variance %', c.id,
            corrected, c.variance_minor USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_finance_cashcorrection_within
    BEFORE INSERT ON clinic_finance_cashcorrection
    FOR EACH ROW EXECUTE FUNCTION clinic_correction_within();
"""

DROP_FUNCTIONS = """
DROP TRIGGER clinic_finance_cashcorrection_within ON clinic_finance_cashcorrection;
DROP FUNCTION clinic_correction_within();
DROP TRIGGER clinic_finance_cashclosereview_reviewer ON clinic_finance_cashclosereview;
DROP FUNCTION clinic_close_reviewer();
DROP TRIGGER clinic_finance_receiptclassification_reference
    ON clinic_finance_receiptclassification;
DROP TRIGGER clinic_finance_cashreceipt_reference ON clinic_finance_cashreceipt;
DROP TRIGGER clinic_finance_expense_reference ON clinic_finance_expense;
DROP FUNCTION clinic_reference_once();
DROP TRIGGER clinic_finance_cashclose_expected ON clinic_finance_cashclose;
DROP FUNCTION clinic_close_expected();
DROP TRIGGER clinic_finance_journalline_cash_not_negative ON clinic_finance_journalline;
DROP FUNCTION clinic_cash_not_negative();
DROP TRIGGER clinic_finance_expensecategory_category ON clinic_finance_expensecategory;
DROP TRIGGER clinic_finance_cashaccount_category ON clinic_finance_cashaccount;
DROP FUNCTION clinic_account_category_is();
DROP FUNCTION clinic_s07_document_type();
"""


def _trigger(table: str, suffix: str, timing: str, function: str) -> tuple[str, str]:
    name = f"{table}_{suffix}"
    return (
        f"CREATE TRIGGER {name} {timing} ON {table} FOR EACH ROW EXECUTE FUNCTION {function};",
        f"DROP TRIGGER {name} ON {table};",
    )


class Migration(migrations.Migration):
    dependencies = [
        ("clinic_finance", "0004_cash_records"),
        ("clinic_operations", "0005_review_guards"),
    ]
    operations = [
        *[sql(*refuse_change_trigger(table)) for table in [*APPEND_ONLY, *LOCKABLE]],
        *[narrow_runtime(table) for table in APPEND_ONLY],
        *[narrow_runtime(table, keep_update=True) for table in LOCKABLE],
        sql(FUNCTIONS, DROP_FUNCTIONS),
        *[
            sql(*_trigger(t, "currency", "BEFORE INSERT", "clinic_currency_is_configured()"))
            for t in CURRENCY_TABLES
        ],
        *[
            sql(*_trigger(t, "period", "BEFORE INSERT", "clinic_child_period_open()"))
            for t in DOCUMENT_TYPES
        ],
        *[
            sql(*_trigger(t, "doc_type", "BEFORE INSERT", f"clinic_s07_document_type('{kind}')"))
            for t, kind in DOCUMENT_TYPES.items()
        ],
    ]
