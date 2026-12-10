"""S07 root gate round 2: a close is measured at its own recording position (S07 decision
record D07-13, D07-16, D07-22; task evidence ``review-root-gate.md``, W1 and W2).

The expected amount is the account's whole posted journal when the close is recorded, whatever
the lines' dates, so a correction or reversal recorded before the close is always counted. The
close's cutoff is on or after every posting date already on the account and after the previous
close's cutoff, so that journal is also the journal through the cutoff. Replaces the 0005
check, which summed only the lines dated on or before the cutoff.
"""

from __future__ import annotations

from django.db import migrations

from clinic.operations.dbguards import SEARCH_PATH, sql

CLOSE_EXPECTED = f"""
CREATE OR REPLACE FUNCTION clinic_close_expected() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE ledger_account uuid; balance numeric;
BEGIN
    SELECT account_id INTO ledger_account FROM clinic_finance_cashaccount
    WHERE id = NEW.cash_account_id;
    PERFORM 1 FROM clinic_finance_account WHERE id = ledger_account FOR UPDATE;
    IF EXISTS (SELECT 1 FROM clinic_finance_cashclose c
               WHERE c.cash_account_id = NEW.cash_account_id
                   AND c.cutoff_date >= NEW.cutoff_date) THEN
        RAISE EXCEPTION 'clinic: a close of this account through % or later is recorded',
            NEW.cutoff_date USING ERRCODE = 'check_violation';
    END IF;
    IF EXISTS (SELECT 1 FROM clinic_finance_journalline l
               JOIN clinic_finance_journal j ON j.id = l.journal_id
               WHERE l.account_id = ledger_account AND j.posting_date > NEW.cutoff_date) THEN
        RAISE EXCEPTION 'clinic: the account has postings dated after the cutoff %',
            NEW.cutoff_date USING ERRCODE = 'check_violation';
    END IF;
    SELECT COALESCE(SUM(debit_minor - credit_minor), 0) INTO balance
    FROM clinic_finance_journalline WHERE account_id = ledger_account;
    IF balance <> NEW.expected_minor THEN
        RAISE EXCEPTION 'clinic: expected cash % differs from the posted journal (%)',
            NEW.expected_minor, balance USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;
"""

CLOSE_EXPECTED_BEFORE = f"""
CREATE OR REPLACE FUNCTION clinic_close_expected() RETURNS trigger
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
"""


class Migration(migrations.Migration):
    dependencies = [("clinic_finance", "0007_cash_guards_gate")]
    operations = [sql(CLOSE_EXPECTED, CLOSE_EXPECTED_BEFORE)]
