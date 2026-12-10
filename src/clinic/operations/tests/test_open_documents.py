"""Ledger rows reach only a document whose command is still running (kernel follow-up, G02-21,
staging-rig finding F-S02-1; operations 0006).

The runtime role (the connection every test uses) appends by raw SQL to a document committed
earlier: a copy of each kind of ledger row, a balanced pair of journal lines, a whole journal.
Every insert is refused. Rows a running command writes under its own documents are accepted,
including after a nested command committed its own record. This is defence in depth, not a
boundary against the role itself (the migration's docstring says what it does not cover).
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from django.db import IntegrityError, connection, transaction

from clinic.finance.ledger import Entry
from clinic.finance.models import Journal
from clinic.inventory import ledger as stock
from clinic.inventory.models import StockMovement, StockScope
from clinic.operations.kernel import Posting, run_command
from clinic.operations.models import PostedDocument
from clinic.operations.testing import (
    SYN_MONEY,
    SYN_STOCK,
    Apply,
    Created,
    Line,
    Owe,
    Pay,
    StockWorld,
    lcu,
    post_reference,
)

pytestmark = pytest.mark.django_db

REFUSED = "committed by an earlier command"
TABLES = [
    "clinic_inventory_stockmovement",
    "clinic_inventory_stocklayer",
    "clinic_inventory_layerallocation",
    "clinic_finance_journal",
    "clinic_finance_journalline",
    "clinic_finance_obligation",
    "clinic_finance_settlement",
    "clinic_finance_allocation",
    "clinic_operations_documentdependency",
]


@pytest.fixture
def posted(world: StockWorld) -> Created:
    """Two committed documents holding one row of every guarded kind."""
    supplier = uuid.uuid4()
    created = Created()
    post_reference(
        world.ctx(), uuid.uuid4(), doc_type=SYN_MONEY, capability="invoice.post",
        lines=[Line(world.batch_a, world.pharmacy, "10", "receipt", "0.10")],
        entries=[Entry(world.purchases, debit=lcu(100)), Entry(world.payable, credit=lcu(100))],
        owe=[Owe(supplier, lcu(100))], pay=[Pay(supplier, lcu(60))], created=created,
    )  # fmt: skip
    post_reference(
        world.ctx(), uuid.uuid4(), doc_type=SYN_MONEY, capability="invoice.post",
        lines=[Line(world.batch_a, world.pharmacy, "-3", "issue")],
        apply=[Apply(created.settlements[0], [(created.obligations[0], lcu(60))])],
    )  # fmt: skip
    return created


def _copy(table: str, extra: str = "") -> None:
    """Insert a copy of one committed row of ``table`` with a new id, as the runtime role."""
    overrides = "jsonb_build_object('id', gen_random_uuid())" + extra
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(
            f"INSERT INTO {table} SELECT (jsonb_populate_record(NULL::{table}, "  # noqa: S608
            f"to_jsonb(r) || {overrides})).* FROM {table} r LIMIT 1"
        )


@pytest.mark.parametrize("table", TABLES)
def test_raw_sql_cannot_add_a_row_to_a_committed_document(
    posted: Created, world: StockWorld, table: str
) -> None:
    extra = ""
    if table == "clinic_inventory_stockmovement":
        # Give the copy the scope's next sequence, so the sequence guard passes and the
        # refusal is this one.
        scope = StockScope.objects.get(item=world.item, location=world.pharmacy)
        StockScope.objects.filter(pk=scope.pk).update(last_sequence=scope.last_sequence + 1)
        extra = f" || jsonb_build_object('sequence', {scope.last_sequence + 1})"
    with pytest.raises(IntegrityError, match=REFUSED):
        _copy(table, extra)


_PAIR = (
    "INSERT INTO clinic_finance_journalline (id, journal_id, line_no, account_id, debit_minor, "
    "credit_minor, currency_code) SELECT gen_random_uuid(), journal_id, %s, account_id, %s, %s, "
    "currency_code FROM clinic_finance_journalline WHERE journal_id = %s LIMIT 1"
)
_WHOLE = (
    "INSERT INTO clinic_finance_journal (id, document_id, purpose, revision, currency_code, "
    "posting_date, posted_at) SELECT gen_random_uuid(), document_id, 'raw', 1, currency_code, "
    "posting_date, posted_at FROM clinic_finance_journal WHERE id = %s"
)


def _append_pair(journal: Journal) -> None:
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(_PAIR, [91, 7, 0, str(journal.pk)])
        cursor.execute(_PAIR, [92, 0, 7, str(journal.pk)])


def _append_journal(journal: Journal) -> None:
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(_WHOLE, [str(journal.pk)])


def test_a_balanced_pair_or_a_whole_journal_cannot_be_appended(posted: Created) -> None:
    """The two shapes the staging rig appended (F-S02-1)."""
    journal = Journal.objects.order_by("posted_at").first()
    assert journal is not None
    with pytest.raises(IntegrityError, match=REFUSED):
        _append_pair(journal)
    with pytest.raises(IntegrityError, match=REFUSED):
        _append_journal(journal)


def test_a_command_writes_under_its_own_document_after_a_nested_command_committed(
    world: StockWorld,
) -> None:
    """The record that closes a document is its own command's: a command nested in another
    (inside the outer transaction) closes only its own documents."""
    post_reference(world.ctx(), uuid.uuid4(), lines=[Line(world.batch_a, world.pharmacy, "5")])

    def outer(posting: Posting) -> dict[str, Any]:
        document = posting.open_document(
            SYN_STOCK, source_kind="syn.outer", source_id=uuid.uuid4(), reason="SYN outer"
        )
        post_reference(world.ctx(), uuid.uuid4(), lines=[Line(world.batch_a, world.pharmacy, "1")])
        line = stock.StockLine(1, "issue", world.batch_a, world.pharmacy, "-2")
        stock.post_lines(posting, document, [line])
        return {}

    outcome = run_command(
        world.ctx(),
        operation="syn.outer",
        key=uuid.uuid4(),
        payload={},
        capabilities=("receipt.post",),
        classification="stock",
        body=outer,
    )
    assert StockMovement.objects.filter(document_id=outcome.document_id).count() == 1
    assert stock.on_hand(world.batch_a, world.pharmacy) == 4
    # Once committed, that outer document is closed too.
    document = PostedDocument.objects.get(pk=outcome.document_id)
    assert document.operation_key == outcome.key


def test_the_guard_is_on_every_ledger_table() -> None:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT c.relname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
            "WHERE t.tgname = c.relname || '_within_command' AND t.tgenabled = 'O'"
        )
        assert sorted(row[0] for row in cursor.fetchall()) == sorted(TABLES)
