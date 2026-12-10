"""S07 root gate round 1: guards replaced in place (S07 decision record D07-12, D07-16, D07-21;
task evidence ``review-root-gate.md``).

- A correction belongs to one close and moves only that close's own difference as recorded,
  less its own corrections that stand; only the account's latest close (in recording order) is
  corrected; neither the person who recorded it nor anyone who recorded an earlier close whose
  open difference it carries posts it (G07-01, G07-02, G07-04). Replaces the 0006 rule, which
  measured every correction of the account against the journal through the cutoff.
- A typed S07 row belongs to a posted document of its own type or of that type's restricted
  twin for a salary-paying account (``<type>.salary``, G07-03).
- A payment row belongs to any posted (not reversal) document, so another slice's own document
  type carries its payments; the row is restricted exactly when its document is (G07-05).
"""

from __future__ import annotations

from django.db import migrations

from clinic.operations.dbguards import SEARCH_PATH, sql

DOCUMENT_TYPE = f"""
CREATE OR REPLACE FUNCTION clinic_s07_document_type() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE d clinic_operations_posteddocument%ROWTYPE;
BEGIN
    SELECT * INTO d FROM clinic_operations_posteddocument WHERE id = NEW.document_id;
    IF d.doc_type IS NULL OR d.purpose <> 'post'
        OR d.doc_type NOT IN (TG_ARGV[0], TG_ARGV[0] || '.salary') THEN
        RAISE EXCEPTION 'clinic: a % row belongs to a posted % document', TG_TABLE_NAME,
            TG_ARGV[0] USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;
"""

DOCUMENT_TYPE_BEFORE = f"""
CREATE OR REPLACE FUNCTION clinic_s07_document_type() RETURNS trigger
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
"""

PAYMENT_DOCUMENT = f"""
CREATE FUNCTION clinic_payment_document() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE d clinic_operations_posteddocument%ROWTYPE;
BEGIN
    SELECT * INTO d FROM clinic_operations_posteddocument WHERE id = NEW.document_id;
    IF d.id IS NULL OR d.purpose <> 'post' THEN
        RAISE EXCEPTION 'clinic: a payment belongs to a posted document, not a reversal'
            USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.restricted <> (d.classification = 'restricted') THEN
        RAISE EXCEPTION 'clinic: a payment is restricted exactly when its document is'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;
DROP TRIGGER clinic_finance_payment_doc_type ON clinic_finance_payment;
CREATE TRIGGER clinic_finance_payment_document BEFORE INSERT ON clinic_finance_payment
    FOR EACH ROW EXECUTE FUNCTION clinic_payment_document();
"""

PAYMENT_DOCUMENT_BEFORE = """
DROP TRIGGER clinic_finance_payment_document ON clinic_finance_payment;
DROP FUNCTION clinic_payment_document();
CREATE TRIGGER clinic_finance_payment_doc_type BEFORE INSERT ON clinic_finance_payment
    FOR EACH ROW EXECUTE FUNCTION clinic_s07_document_type('finance.payment');
"""

CORRECTION = f"""
CREATE OR REPLACE FUNCTION clinic_correction_within() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE c clinic_finance_cashclose%ROWTYPE; dc clinic_operations_posteddocument%ROWTYPE;
    ledger_account uuid; corrector uuid; corrected numeric; still_open numeric; prev record;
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
    SELECT * INTO dc FROM clinic_operations_posteddocument WHERE id = c.document_id;
    SELECT posted_by_id INTO corrector FROM clinic_operations_posteddocument
    WHERE id = NEW.document_id;
    SELECT account_id INTO ledger_account FROM clinic_finance_cashaccount
    WHERE id = c.cash_account_id;
    -- A close of the account is recorded under the same lock (clinic_close_expected).
    PERFORM 1 FROM clinic_finance_account WHERE id = ledger_account FOR UPDATE;
    IF EXISTS (
        SELECT 1 FROM clinic_finance_cashclose c2
        JOIN clinic_operations_posteddocument d2 ON d2.id = c2.document_id
        WHERE c2.cash_account_id = c.cash_account_id
            AND (length(d2.number), d2.number) > (length(dc.number), dc.number)
    ) THEN
        RAISE EXCEPTION 'clinic: close % is replaced by a later close of its account', c.id
            USING ERRCODE = 'check_violation';
    END IF;
    IF dc.posted_by_id = corrector THEN
        RAISE EXCEPTION 'clinic: the person who recorded a cash close does not correct it'
            USING ERRCODE = 'check_violation';
    END IF;
    FOR prev IN
        SELECT c2.id, c2.variance_minor, d2.posted_by_id
        FROM clinic_finance_cashclose c2
        JOIN clinic_operations_posteddocument d2 ON d2.id = c2.document_id
        WHERE c2.cash_account_id = c.cash_account_id
            AND (length(d2.number), d2.number) < (length(dc.number), dc.number)
        ORDER BY length(d2.number) DESC, d2.number DESC
    LOOP
        SELECT prev.variance_minor - COALESCE(SUM(x.amount_minor), 0) INTO still_open
        FROM clinic_finance_cashcorrection x
        WHERE x.close_id = prev.id AND NOT EXISTS (
            SELECT 1 FROM clinic_operations_posteddocument r
            WHERE r.reversal_of_id = x.document_id);
        EXIT WHEN still_open = 0;
        IF prev.posted_by_id = corrector THEN
            RAISE EXCEPTION 'clinic: the person who recorded an earlier open close does not '
                'correct a close that carries its difference' USING ERRCODE = 'check_violation';
        END IF;
    END LOOP;
    SELECT COALESCE(SUM(x.amount_minor), 0) + NEW.amount_minor INTO corrected
    FROM clinic_finance_cashcorrection x
    WHERE x.close_id = c.id AND NOT EXISTS (
        SELECT 1 FROM clinic_operations_posteddocument r WHERE r.reversal_of_id = x.document_id);
    IF sign(NEW.amount_minor) <> sign(c.variance_minor) OR abs(corrected) > abs(c.variance_minor)
    THEN
        RAISE EXCEPTION 'clinic: corrections of close % would total % of its difference %',
            c.id, corrected, c.variance_minor USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;
"""

CORRECTION_BEFORE = f"""
CREATE OR REPLACE FUNCTION clinic_correction_within() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE c clinic_finance_cashclose%ROWTYPE; ledger_account uuid; maker uuid; corrector uuid;
    effective numeric; live numeric;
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
    SELECT posted_by_id INTO maker FROM clinic_operations_posteddocument WHERE id = c.document_id;
    SELECT posted_by_id INTO corrector FROM clinic_operations_posteddocument
    WHERE id = NEW.document_id;
    IF maker = corrector THEN
        RAISE EXCEPTION 'clinic: the person who recorded a cash close does not correct it'
            USING ERRCODE = 'check_violation';
    END IF;
    SELECT account_id INTO ledger_account FROM clinic_finance_cashaccount
    WHERE id = c.cash_account_id;
    PERFORM 1 FROM clinic_finance_account WHERE id = ledger_account FOR UPDATE;
    SELECT COALESCE(SUM(l.debit_minor - l.credit_minor), 0) INTO effective
    FROM clinic_finance_journalline l
    JOIN clinic_finance_journal j ON j.id = l.journal_id
    WHERE l.account_id = ledger_account AND j.document_id <> NEW.document_id
        AND (j.posting_date <= c.cutoff_date OR j.purpose = 'cash_correction');
    live := c.counted_minor - effective;
    IF sign(NEW.amount_minor) <> sign(live) OR abs(NEW.amount_minor) > abs(live) THEN
        RAISE EXCEPTION 'clinic: correction % of close % exceeds the uncorrected %',
            NEW.amount_minor, c.id, live USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;
"""


class Migration(migrations.Migration):
    dependencies = [("clinic_finance", "0006_cash_guards_review")]
    operations = [
        sql(DOCUMENT_TYPE, DOCUMENT_TYPE_BEFORE),
        sql(PAYMENT_DOCUMENT, PAYMENT_DOCUMENT_BEFORE),
        sql(CORRECTION, CORRECTION_BEFORE),
    ]
