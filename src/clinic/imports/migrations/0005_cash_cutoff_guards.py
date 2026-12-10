"""Opening cutoff guards for cash (wave board G10-20; decisions D10-40, D07-30).

A standing cash opening (S10's ``CashOpening`` whose document is not reversed) is the account's
balance at the end of its cutoff date. The services refuse a later posting dated on or before
it (``finance.cash.refuse_before_opening``); these triggers keep the rule when a write goes
around them, including the generic reversal:

- a journal line on the opening's ledger account under a journal dated on or before the cutoff,
  other than the opening's own lines (the opening's reversal is not refused: once its reversal
  document exists the opening no longer stands). The cash account's ledger row is locked first,
  as S07's non-negative check locks it, so an opening being posted is waited for and then seen;
- a cash receipt, supplier refund or payment out of the account whose own date (received,
  paid) is on or before the cutoff, a transfer whose date is on or before either side's cutoff,
  and a cash close whose cutoff is on or before it.

The functions read S07's and S06's tables and S10's opening table; they live with S10, which
owns the openings, and act only on accounts that have one (no opening, no change).
"""

from __future__ import annotations

from django.db import migrations

from clinic.operations.dbguards import SEARCH_PATH, sql

STANDING = """NOT EXISTS (SELECT 1 FROM clinic_operations_posteddocument x
                        WHERE x.reversal_of_id = o.document_id)"""


def _covers(cash_account: str, dated: str) -> str:
    """A standing cash opening of the account whose cutoff is on or after the date."""
    return f"""EXISTS (SELECT 1 FROM clinic_imports_cashopening o
            WHERE o.cash_account_id = {cash_account} AND o.cutoff_date >= {dated}
                AND {STANDING})"""


CASH_CUTOFF = f"""
CREATE FUNCTION clinic_imports_cash_line_cutoff() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE cash uuid; doc uuid; booked date;
BEGIN
    SELECT id INTO cash FROM clinic_finance_cashaccount WHERE account_id = NEW.account_id;
    IF cash IS NULL THEN
        RETURN NEW;
    END IF;
    PERFORM 1 FROM clinic_finance_account WHERE id = NEW.account_id FOR UPDATE;
    SELECT document_id, posting_date INTO doc, booked
    FROM clinic_finance_journal WHERE id = NEW.journal_id;
    IF EXISTS (SELECT 1 FROM clinic_imports_cashopening o
               WHERE o.cash_account_id = cash AND o.cutoff_date >= booked
                   AND o.document_id <> doc AND {STANDING}) THEN
        RAISE EXCEPTION 'clinic: the cash opening of this account already contains %', booked
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_imports_cash_line_cutoff
    BEFORE INSERT ON clinic_finance_journalline
    FOR EACH ROW EXECUTE FUNCTION clinic_imports_cash_line_cutoff();

CREATE FUNCTION clinic_imports_cash_dated_cutoff() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE first_account uuid; second_account uuid; dated date;
BEGIN
    IF TG_TABLE_NAME = 'clinic_finance_cashtransfer' THEN
        first_account := NEW.source_id;
        second_account := NEW.target_id;
        dated := NEW.transfer_date;
    ELSIF TG_TABLE_NAME = 'clinic_finance_payment' THEN
        first_account := NEW.cash_account_id;
        dated := NEW.paid_date;
    ELSIF TG_TABLE_NAME = 'clinic_finance_cashclose' THEN
        first_account := NEW.cash_account_id;
        dated := NEW.cutoff_date;
    ELSE
        first_account := NEW.cash_account_id;
        dated := NEW.received_date;
    END IF;
    IF {_covers("first_account", "dated")} OR {_covers("second_account", "dated")} THEN
        RAISE EXCEPTION 'clinic: the cash opening of this account already contains %', dated
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;
"""

DATED_TABLES = (
    "clinic_finance_cashreceipt",
    "clinic_finance_payment",
    "clinic_finance_cashtransfer",
    "clinic_finance_cashclose",
    "clinic_finance_supplierrefund",
)
DATED_TRIGGERS = "\n".join(
    f"CREATE TRIGGER {table}_cash_opening_cutoff BEFORE INSERT ON {table}\n"
    "    FOR EACH ROW EXECUTE FUNCTION clinic_imports_cash_dated_cutoff();"
    for table in DATED_TABLES
)
DROP_DATED_TRIGGERS = "\n".join(
    f"DROP TRIGGER {table}_cash_opening_cutoff ON {table};" for table in DATED_TABLES
)

DROP_CASH_CUTOFF = """
DROP TRIGGER clinic_imports_cash_line_cutoff ON clinic_finance_journalline;
DROP FUNCTION clinic_imports_cash_line_cutoff();
DROP FUNCTION clinic_imports_cash_dated_cutoff();
"""


class Migration(migrations.Migration):
    dependencies = [("clinic_imports", "0004_approver_is_not_the_preparer")]

    operations = [
        sql(CASH_CUTOFF, DROP_CASH_CUTOFF),
        sql(DATED_TRIGGERS, DROP_DATED_TRIGGERS),
    ]
