"""Database guards for the journal, obligations and allocations (S02).

- Append-only: journals, journal lines and allocations (runtime grants revoked and a trigger
  for every role); obligations and settlements refuse UPDATE and DELETE by trigger, keeping the
  UPDATE grant only for row locks. An account keeps its code, category, currency and
  restriction; it is never deleted.
- One currency (G00-08): every account, journal, line, obligation, settlement and allocation
  carries the ClinicConfig currency code, or the insert is refused; a line's code also equals
  its journal's and its account's.
- Balanced at commit: a deferred constraint trigger requires every journal to have at least two
  lines whose debits equal their credits.
- Allocations: the insert locks the settlement and then the obligation, refuses different
  counterparties or currencies, and a deferred check keeps each total between zero and the
  amount. The lock makes a concurrent second allocation see the first one at commit.
"""

from __future__ import annotations

from django.db import migrations

from clinic.operations.dbguards import (
    SEARCH_PATH,
    grant_execute,
    narrow_runtime,
    refuse_change_trigger,
    sql,
)

APPEND_ONLY = ["clinic_finance_journal", "clinic_finance_journalline", "clinic_finance_allocation"]
LOCKABLE = ["clinic_finance_obligation", "clinic_finance_settlement"]
CURRENCY_TABLES = [
    "clinic_finance_account",
    "clinic_finance_journal",
    "clinic_finance_journalline",
    "clinic_finance_obligation",
    "clinic_finance_settlement",
    "clinic_finance_allocation",
]

FUNCTIONS = f"""
CREATE FUNCTION clinic_currency_is_configured() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE configured varchar;
BEGIN
    SELECT currency_code INTO configured FROM clinic_operations_clinicconfig WHERE singleton;
    IF configured IS NULL OR NEW.currency_code <> configured THEN
        RAISE EXCEPTION 'clinic: % is not the configured currency (%)',
            NEW.currency_code, configured USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;

CREATE FUNCTION clinic_account_fixed() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
BEGIN
    IF TG_OP = 'DELETE' OR NEW.id <> OLD.id OR NEW.code <> OLD.code
            OR NEW.category <> OLD.category OR NEW.currency_code <> OLD.currency_code
            OR NEW.restricted <> OLD.restricted THEN
        RAISE EXCEPTION 'clinic: an account keeps its code, category, currency and restriction'
            USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_finance_account_fixed
    BEFORE UPDATE OR DELETE ON clinic_finance_account
    FOR EACH ROW EXECUTE FUNCTION clinic_account_fixed();

CREATE FUNCTION clinic_line_matches() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE journal_currency varchar; account_currency varchar;
BEGIN
    SELECT currency_code INTO journal_currency FROM clinic_finance_journal
    WHERE id = NEW.journal_id;
    SELECT currency_code INTO account_currency FROM clinic_finance_account
    WHERE id = NEW.account_id;
    IF NEW.currency_code <> journal_currency OR NEW.currency_code <> account_currency THEN
        RAISE EXCEPTION 'clinic: a journal line is in its journal''s and account''s currency'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_finance_journalline_matches
    BEFORE INSERT ON clinic_finance_journalline
    FOR EACH ROW EXECUTE FUNCTION clinic_line_matches();

CREATE FUNCTION clinic_check_journal(p_journal uuid) RETURNS void
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE lines integer; debits numeric; credits numeric;
BEGIN
    SELECT COUNT(*), COALESCE(SUM(debit_minor), 0), COALESCE(SUM(credit_minor), 0)
    INTO lines, debits, credits
    FROM clinic_finance_journalline WHERE journal_id = p_journal;
    IF lines < 2 OR debits <> credits THEN
        RAISE EXCEPTION 'clinic: journal % is unbalanced (% lines, debits %, credits %)',
            p_journal, lines, debits, credits USING ERRCODE = 'check_violation';
    END IF;
END
$$;
CREATE FUNCTION clinic_journal_deferred() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
BEGIN
    IF TG_TABLE_NAME = 'clinic_finance_journal' THEN
        PERFORM clinic_check_journal(NEW.id);
    ELSE
        PERFORM clinic_check_journal(NEW.journal_id);
    END IF;
    RETURN NULL;
END
$$;
CREATE CONSTRAINT TRIGGER clinic_finance_journal_balanced
    AFTER INSERT ON clinic_finance_journal
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION clinic_journal_deferred();
CREATE CONSTRAINT TRIGGER clinic_finance_journalline_balanced
    AFTER INSERT ON clinic_finance_journalline
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION clinic_journal_deferred();

CREATE FUNCTION clinic_allocation_lock() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE s clinic_finance_settlement%ROWTYPE; o clinic_finance_obligation%ROWTYPE;
BEGIN
    SELECT * INTO s FROM clinic_finance_settlement WHERE id = NEW.settlement_id FOR UPDATE;
    SELECT * INTO o FROM clinic_finance_obligation WHERE id = NEW.obligation_id FOR UPDATE;
    IF s.counterparty_kind <> o.counterparty_kind OR s.counterparty_id <> o.counterparty_id
            OR s.currency_code <> o.currency_code OR NEW.currency_code <> o.currency_code THEN
        RAISE EXCEPTION 'clinic: an allocation joins one counterparty in one currency'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_finance_allocation_lock
    BEFORE INSERT ON clinic_finance_allocation
    FOR EACH ROW EXECUTE FUNCTION clinic_allocation_lock();

CREATE FUNCTION clinic_allocation_deferred() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE total bigint; limit_minor bigint;
BEGIN
    SELECT COALESCE(SUM(amount_minor), 0) INTO total FROM clinic_finance_allocation
    WHERE obligation_id = NEW.obligation_id;
    SELECT amount_minor INTO limit_minor FROM clinic_finance_obligation
    WHERE id = NEW.obligation_id;
    IF total < 0 OR total > limit_minor THEN
        RAISE EXCEPTION 'clinic: obligation % would be allocated % of %',
            NEW.obligation_id, total, limit_minor USING ERRCODE = 'check_violation';
    END IF;
    SELECT COALESCE(SUM(amount_minor), 0) INTO total FROM clinic_finance_allocation
    WHERE settlement_id = NEW.settlement_id;
    SELECT amount_minor INTO limit_minor FROM clinic_finance_settlement
    WHERE id = NEW.settlement_id;
    IF total < 0 OR total > limit_minor THEN
        RAISE EXCEPTION 'clinic: settlement % would allocate % of %',
            NEW.settlement_id, total, limit_minor USING ERRCODE = 'check_violation';
    END IF;
    RETURN NULL;
END
$$;
CREATE CONSTRAINT TRIGGER clinic_finance_allocation_within
    AFTER INSERT ON clinic_finance_allocation
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION clinic_allocation_deferred();
"""

DROP_FUNCTIONS = """
DROP TRIGGER clinic_finance_allocation_within ON clinic_finance_allocation;
DROP FUNCTION clinic_allocation_deferred();
DROP TRIGGER clinic_finance_allocation_lock ON clinic_finance_allocation;
DROP FUNCTION clinic_allocation_lock();
DROP TRIGGER clinic_finance_journalline_balanced ON clinic_finance_journalline;
DROP TRIGGER clinic_finance_journal_balanced ON clinic_finance_journal;
DROP FUNCTION clinic_journal_deferred();
DROP FUNCTION clinic_check_journal(uuid);
DROP TRIGGER clinic_finance_journalline_matches ON clinic_finance_journalline;
DROP FUNCTION clinic_line_matches();
DROP TRIGGER clinic_finance_account_fixed ON clinic_finance_account;
DROP FUNCTION clinic_account_fixed();
DROP FUNCTION clinic_currency_is_configured();
"""


def _currency_trigger(table: str) -> tuple[str, str]:
    name = f"{table}_currency"
    return (
        f"CREATE TRIGGER {name} BEFORE INSERT OR UPDATE ON {table} "
        "FOR EACH ROW EXECUTE FUNCTION clinic_currency_is_configured();",
        f"DROP TRIGGER {name} ON {table};",
    )


class Migration(migrations.Migration):
    dependencies = [
        ("clinic_finance", "0001_initial"),
        ("clinic_operations", "0004_posting_guards"),
    ]
    operations = [
        *[sql(*refuse_change_trigger(table)) for table in [*APPEND_ONLY, *LOCKABLE]],
        *[narrow_runtime(table) for table in APPEND_ONLY],
        *[narrow_runtime(table, keep_update=True) for table in LOCKABLE],
        narrow_runtime("clinic_finance_account", keep_update=True),
        sql(FUNCTIONS, DROP_FUNCTIONS),
        *[sql(*_currency_trigger(table)) for table in CURRENCY_TABLES],
        grant_execute("clinic_check_journal(uuid)"),
    ]
