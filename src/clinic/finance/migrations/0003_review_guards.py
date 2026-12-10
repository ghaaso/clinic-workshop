"""Finance guards added after the S02 refutation review (review round 1, R3).

- A journal is dated on its document's posting date (a journal can no longer be written into a
  closed period under an open document's name).
- Journals, obligations, settlements and allocations may be inserted only while their
  document's posting date is open (``clinic_child_period_open``, operations 0005), and so
  may a journal line, through its journal (root gate G02-01: two balanced lines added to a
  closed-period journal would otherwise pass every check).
"""

from __future__ import annotations

from django.db import migrations

from clinic.operations.dbguards import SEARCH_PATH, sql

CHILD_TABLES = [
    "clinic_finance_journal",
    "clinic_finance_obligation",
    "clinic_finance_settlement",
    "clinic_finance_allocation",
]

FUNCTIONS = f"""
CREATE FUNCTION clinic_journal_dated() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE booked date;
BEGIN
    SELECT posting_date INTO booked FROM clinic_operations_posteddocument
    WHERE id = NEW.document_id;
    IF NEW.posting_date IS DISTINCT FROM booked THEN
        RAISE EXCEPTION 'clinic: a journal is dated on its document''s posting date (%)', booked
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_finance_journal_dated
    BEFORE INSERT ON clinic_finance_journal
    FOR EACH ROW EXECUTE FUNCTION clinic_journal_dated();

CREATE FUNCTION clinic_journal_line_period_open() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE booked date; boundary date;
BEGIN
    SELECT d.posting_date INTO booked
    FROM clinic_finance_journal j
    JOIN clinic_operations_posteddocument d ON d.id = j.document_id
    WHERE j.id = NEW.journal_id;
    SELECT closed_through INTO boundary
    FROM clinic_operations_periodcontrol WHERE singleton FOR SHARE;
    IF boundary IS NOT NULL AND booked <= boundary THEN
        RAISE EXCEPTION 'clinic: document dated % is in the period closed through %',
            booked, boundary USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_finance_journalline_period
    BEFORE INSERT ON clinic_finance_journalline
    FOR EACH ROW EXECUTE FUNCTION clinic_journal_line_period_open();
"""

DROP_FUNCTIONS = """
DROP TRIGGER clinic_finance_journalline_period ON clinic_finance_journalline;
DROP FUNCTION clinic_journal_line_period_open();
DROP TRIGGER clinic_finance_journal_dated ON clinic_finance_journal;
DROP FUNCTION clinic_journal_dated();
"""


def _period_trigger(table: str) -> tuple[str, str]:
    name = f"{table}_period"
    return (
        f"CREATE TRIGGER {name} BEFORE INSERT ON {table} "
        "FOR EACH ROW EXECUTE FUNCTION clinic_child_period_open();",
        f"DROP TRIGGER {name} ON {table};",
    )


class Migration(migrations.Migration):
    dependencies = [
        ("clinic_finance", "0002_journal_guards"),
        ("clinic_operations", "0005_review_guards"),
    ]
    operations = [
        sql(FUNCTIONS, DROP_FUNCTIONS),
        *[sql(*_period_trigger(table)) for table in CHILD_TABLES],
    ]
