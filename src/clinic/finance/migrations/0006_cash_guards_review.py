"""S07 review round 1: two cash guards from 0005 replaced in place (S07 decision record D07-04,
D07-16; task evidence ``review-round-1.md``).

- No registered cash account's recorded balance goes below zero on any posting date, not only
  in total: a backdated payment cannot spend cash received later (finding F5).
- A correction moves recorded cash toward a reviewed close's count by at most what is still
  uncorrected, measured live: the counted amount less the journal through the cutoff plus every
  correction of the account (from any close, reversals included), excluding the new document's
  own lines. So two closes cannot both correct one shortfall, and a late posting dated on or
  before the cutoff shrinks what is left to correct (F2, F3). The person who recorded the close
  does not post its correction (F7).
"""

from __future__ import annotations

from django.db import migrations

from clinic.operations.dbguards import SEARCH_PATH, sql

FUNCTIONS = f"""
CREATE OR REPLACE FUNCTION clinic_cash_not_negative() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE lowest numeric; on_date date;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM clinic_finance_cashaccount WHERE account_id = NEW.account_id)
    THEN
        RETURN NULL;
    END IF;
    PERFORM 1 FROM clinic_finance_account WHERE id = NEW.account_id FOR UPDATE;
    SELECT s.running, s.posting_date INTO lowest, on_date FROM (
        SELECT j.posting_date,
            SUM(SUM(l.debit_minor - l.credit_minor)) OVER (ORDER BY j.posting_date) AS running
        FROM clinic_finance_journalline l
        JOIN clinic_finance_journal j ON j.id = l.journal_id
        WHERE l.account_id = NEW.account_id
        GROUP BY j.posting_date
    ) s ORDER BY s.running, s.posting_date LIMIT 1;
    IF lowest < 0 THEN
        RAISE EXCEPTION 'clinic: cash account % would hold % on %', NEW.account_id, lowest,
            on_date USING ERRCODE = 'check_violation';
    END IF;
    RETURN NULL;
END
$$;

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

PREVIOUS = f"""
CREATE OR REPLACE FUNCTION clinic_cash_not_negative() RETURNS trigger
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

CREATE OR REPLACE FUNCTION clinic_correction_within() RETURNS trigger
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
"""


class Migration(migrations.Migration):
    dependencies = [("clinic_finance", "0005_cash_guards")]
    operations = [sql(FUNCTIONS, PREVIOUS)]
