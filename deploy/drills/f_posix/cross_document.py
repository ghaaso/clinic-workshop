"""Drill (f), check 4 helper (G02-21): does the DATABASE stop the runtime role from appending ledger rows
to a document that belongs to a different posting?

    clinic-python /opt/clinic-rig/deploy/drills/f_posix/cross_document.py

Connects as the application's RUNTIME role (production settings; it prints current_user to prove it).
Inside ONE database transaction that is ROLLED BACK at the end (no row survives; it verifies that) it:

  1. creates, through the application's models, a synthetic user, two accounts, an existing posted
     document A with a balanced journal (two lines), and a second document B standing for "the
     posting that is open now" (the only document whose command would be allowed to write);
  2. forces the commit-time (deferred) checks to run with SET CONSTRAINTS ALL IMMEDIATE, which is what
     "document A was committed earlier" means for the triggers;
  3. as "command B", by RAW SQL that bypasses ``Posting.require_own`` (a Python-only check), tries to
       a. add a balanced pair of lines to A's existing journal,
       b. add a lone unbalanced line to A's journal      (control: the guard that does exist),
       c. add a whole new balanced journal to document A,
       d. repeat (a) after the period containing A is closed  (control: the other guard that exists).

A document is not "open" or "closed" in the database; the only notions the triggers have are the closed
period boundary and the commit-time balance. So (a) and (c) are expected to be ACCEPTED (the known gap
G02-21); (b) and (d) are expected to be refused. Stock movements are not exercised live: they need an
item, batch, scope, layer and balance row set (see the host script's note).
"""

from __future__ import annotations

import inspect
import os
import sys
import uuid
from datetime import UTC, datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _drill as d

d.bootstrap_django()

from django.conf import settings  # noqa: E402
from django.db import DatabaseError, connection, transaction  # noqa: E402

from clinic.finance.models import Account, Journal, JournalLine  # noqa: E402
from clinic.identity.models import User  # noqa: E402
from clinic.operations import config as ops_config  # noqa: E402
from clinic.operations.kernel import Posting  # noqa: E402
from clinic.operations.models import ClinicConfig, PeriodControl, PostedDocument  # noqa: E402


class _Rollback(Exception):
    pass


def sql(statement: str, params: list | None = None) -> None:
    with connection.cursor() as cursor:
        cursor.execute(statement, params or [])


def attempt(label: str, work) -> DatabaseError | None:
    """Run ``work`` in a savepoint, then force the deferred checks; return the database error, if any."""
    error: DatabaseError | None = None
    try:
        with transaction.atomic():
            work()
            sql("SET CONSTRAINTS ALL IMMEDIATE")
    except DatabaseError as raised:
        error = raised
    sql("SET CONSTRAINTS ALL DEFERRED")
    shown = (
        "ACCEPTED by the database" if error is None else f"REFUSED: {str(error).splitlines()[0]}"
    )
    d.say(f"{label}: {shown}")
    return error


LINE_SQL = (
    "INSERT INTO clinic_finance_journalline (id, journal_id, line_no, account_id, debit_minor, "
    "credit_minor, currency_code, obligation_id, counterparty_kind, counterparty_id) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, NULL, '', NULL)"
)
JOURNAL_SQL = (
    "INSERT INTO clinic_finance_journal (id, document_id, purpose, revision, currency_code, "
    "posting_date, reversal_of_id, posted_at) VALUES (%s, %s, %s, 1, %s, %s, NULL, %s)"
)


def demo() -> None:
    now = datetime.now(UTC)
    today = now.date()
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT current_user, session_user, r.rolsuper, r.rolcreatedb, r.rolinherit "
            "FROM pg_roles r WHERE r.rolname = current_user"
        )
        who = cursor.fetchone()
    d.say(
        f"connected as current_user={who[0]} session_user={who[1]} superuser={who[2]} createdb={who[3]} inherit={who[4]}"
    )
    kernel_file = inspect.getsourcefile(Posting.require_own)
    d.say(
        f"the only protection in code: {os.path.relpath(kernel_file, settings.BASE_DIR)}:"
        f"{inspect.getsourcelines(Posting.require_own)[1]} Posting.require_own (a Python check, bypassed below by raw SQL)"
    )

    config = (
        ops_config.current()
    )  # the application's own getter; creates the row inside this transaction if absent
    currency = config.currency_code
    user = User.objects.create_user("syn-drill-f-g0221", "SYN Drill F G02-21")
    debit_account = Account.objects.create(
        code="SYN-DRILL-F-1", name="SYN drill expense", category="operating_expense",
        currency_code=currency, created_at=now,
    )  # fmt: skip
    credit_account = Account.objects.create(
        code="SYN-DRILL-F-2", name="SYN drill payable", category="expense_payable",
        currency_code=currency, created_at=now,
    )  # fmt: skip

    def document(number: str) -> PostedDocument:
        return PostedDocument.objects.create(
            number=number, doc_type="syn.drill", classification="finance", source_kind="syn.drill",
            source_id=uuid.uuid4(), purpose="post", occurred_at=now, posting_date=today, posted_at=now,
            created_by=user, posted_by=user, policy_version="SYN-DRILL-F", operation_key=uuid.uuid4(),
        )  # fmt: skip

    doc_a, doc_b = document("SYN-DRILL-F-A"), document("SYN-DRILL-F-B")
    journal_a = Journal.objects.create(
        document=doc_a, purpose="syn-drill", revision=1, currency_code=currency,
        posting_date=doc_a.posting_date, posted_at=now,
    )  # fmt: skip
    JournalLine.objects.create(
        journal=journal_a,
        line_no=1,
        account=debit_account,
        debit_minor=100,
        credit_minor=0,
        currency_code=currency,
    )
    JournalLine.objects.create(
        journal=journal_a,
        line_no=2,
        account=credit_account,
        debit_minor=0,
        credit_minor=100,
        currency_code=currency,
    )
    sql(
        "SET CONSTRAINTS ALL IMMEDIATE"
    )  # run the commit-time checks now: document A is "committed"
    sql("SET CONSTRAINTS ALL DEFERRED")
    d.say(
        f"document A {doc_a.number} (journal {journal_a.pk}) has {JournalLine.objects.filter(journal=journal_a).count()} lines; "
        f"document B {doc_b.number} is the posting that is 'open now' and owns no journal"
    )

    def count() -> int:
        return JournalLine.objects.filter(journal=journal_a).count()

    def extra_pair() -> None:
        sql(LINE_SQL, [uuid.uuid4(), journal_a.pk, 3, debit_account.pk, 5, 0, currency])
        sql(LINE_SQL, [uuid.uuid4(), journal_a.pk, 4, credit_account.pk, 0, 5, currency])

    def lone_line() -> None:
        sql(LINE_SQL, [uuid.uuid4(), journal_a.pk, 5, debit_account.pk, 7, 0, currency])

    def new_journal() -> None:
        new_id = uuid.uuid4()
        sql(JOURNAL_SQL, [new_id, doc_a.pk, "syn-drill-extra", currency, doc_a.posting_date, now])
        sql(LINE_SQL, [uuid.uuid4(), new_id, 1, debit_account.pk, 9, 0, currency])
        sql(LINE_SQL, [uuid.uuid4(), new_id, 2, credit_account.pk, 0, 9, currency])

    d.say("\nraw SQL as the runtime role, 'command B' writing into document A:")
    a = attempt("(a) balanced pair of lines added to A's existing journal", extra_pair)
    d.say(f"    lines on A's journal now: {count()}")
    b = attempt("(b) lone unbalanced line added to A's journal", lone_line)
    d.say(f"    lines on A's journal now: {count()}")
    c = attempt("(c) a whole new balanced journal added to document A", new_journal)
    d.say(f"    journals on document A now: {Journal.objects.filter(document=doc_a).count()}")

    control = PeriodControl.objects.first()
    d_error: DatabaseError | None = None
    if control is None:
        d.info("(d) skipped: no period-control row exists in this database")
    else:
        d.say(f"period control before: closed_through={control.closed_through}")

        def close_then_write() -> None:
            sql(
                "UPDATE clinic_operations_periodcontrol SET closed_through = %s WHERE singleton",
                [today],
            )
            extra_pair_again()

        def extra_pair_again() -> None:
            sql(LINE_SQL, [uuid.uuid4(), journal_a.pk, 6, debit_account.pk, 5, 0, currency])
            sql(LINE_SQL, [uuid.uuid4(), journal_a.pk, 7, credit_account.pk, 0, 5, currency])

        d_error = attempt(
            "(d) balanced pair added after A's period is closed (the UPDATE of the boundary and the write share a savepoint)",
            close_then_write,
        )

    if a is None or c is None:
        d.failed(
            "G02-21 CONFIRMED STILL OPEN: the runtime role appended rows to a document it never opened "
            f"((a) lines added={a is None}, (c) whole journal added={c is None}) and every database guard accepted it; "
            "only Posting.require_own (Python) stands in the way"
        )
    else:
        d.passed("G02-21: the database refused both cross-document writes (a) and (c)")
    (d.passed if b is not None else d.failed)(
        "control (b): an unbalanced journal is refused at commit time by the deferred balance trigger"
        if b is not None
        else "control (b): an unbalanced lone line was ACCEPTED (the deferred balance guard did not fire)"
    )
    if control is not None:
        (d.passed if d_error is not None else d.failed)(
            "control (d): once the period is closed the database refuses new lines on a document dated inside it"
            if d_error is not None
            else "control (d): a line was ACCEPTED on a document inside a closed period"
        )
    raise _Rollback


def main() -> None:
    existed_before = ClinicConfig.objects.exists()
    boundary_before = PeriodControl.objects.values_list("closed_through", flat=True).first()
    try:
        with transaction.atomic():
            demo()
    except _Rollback:
        pass
    except Exception as error:  # report, do not hide
        import traceback

        d.say(traceback.format_exc())
        d.info(
            f"G02-21 live demonstration could not complete ({error.__class__.__name__}: {error})"
        )
    left = {
        "posted documents": PostedDocument.objects.filter(number__startswith="SYN-DRILL-F").count(),
        "accounts": Account.objects.filter(code__startswith="SYN-DRILL-F").count(),
        "users": User.objects.filter(username__startswith="syn-drill-f").count(),
        "journals": Journal.objects.filter(purpose__startswith="syn-drill").count(),
        "clinic config rows created by the drill": int(
            ClinicConfig.objects.exists() and not existed_before
        ),
        "period control closed_through": PeriodControl.objects.values_list(
            "closed_through", flat=True
        ).first(),
    }
    d.say(f"after the rollback: {left}")
    clean = not any(v for k, v in left.items() if k != "period control closed_through")
    unchanged = left["period control closed_through"] == boundary_before
    (d.passed if clean and unchanged else d.failed)(
        f"no rows left behind and the period boundary is unchanged ({left}; before={boundary_before})"
    )
    d.finish(0)


if __name__ == "__main__":
    main()
