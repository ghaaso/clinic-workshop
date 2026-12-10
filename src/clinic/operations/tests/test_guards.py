"""Database guards and privileges (T05, T10, T13; gate remainders G00-08 and G00-10).

The runtime role, which every test and the application use, must not be able to change or
delete posted rows or alter the schema; deferred checks reject unbalanced journals and
over-allocations written past the Python services; nobody but the migrator may call the guard
functions. Rows written in a test are visible only to the runtime connection, so the "every
role" half of each guard is shown from the catalogue (an enabled trigger), not by the migrator
updating a row.
"""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from django.conf import settings
from django.db import IntegrityError, ProgrammingError, connection, transaction

from clinic.catalogue import services as catalogue
from clinic.catalogue.models import Item, UnitConversion
from clinic.finance.ledger import Entry
from clinic.finance.models import Allocation, Journal, JournalLine, Obligation
from clinic.identity.permissions import Authority
from clinic.inventory import ledger as stock
from clinic.inventory.models import Batch, LayerAllocation, StockLayer, StockMovement
from clinic.operations import periods
from clinic.operations.kernel import Posting, run_command
from clinic.operations.models import DocumentDependency, PostedDocument
from clinic.operations.reversal import reverse_document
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
    random_tag,
)

pytestmark = pytest.mark.django_db

APPEND_ONLY = [
    "clinic_inventory_stockmovement",
    "clinic_inventory_layerallocation",
    "clinic_finance_journal",
    "clinic_finance_journalline",
    "clinic_finance_allocation",
    "clinic_operations_documentdependency",
    "clinic_operations_operationrecord",
    "clinic_operations_auditevent",
    "clinic_operations_periodclose",
]
# Kept UPDATE for row locks (FOR UPDATE / FOR SHARE); a trigger refuses the update itself.
LOCKABLE = [
    "clinic_operations_posteddocument",
    "clinic_inventory_stocklayer",
    "clinic_inventory_stockscope",
    "clinic_inventory_stockbalance",
    "clinic_finance_obligation",
    "clinic_finance_settlement",
    "clinic_finance_account",
]
CHECK_HELPERS = {
    "clinic_check_holding",
    "clinic_check_journal",
    "clinic_check_movement",
    "clinic_real_data_allowed",  # D11-18: read by the staff and import-mapping guards
}


def _rows(sql: str, params: list[str] | None = None) -> list[tuple[Any, ...]]:
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        return list(cursor.fetchall())


def _execute(sql: str, params: list[str] | None = None) -> None:
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(sql, params)


@pytest.fixture
def posted(world: StockWorld) -> Created:
    """One document of every kind of row: stock, journal, obligation, settlement, allocation."""
    supplier = uuid.uuid4()
    created = Created()
    post_reference(
        world.ctx(),
        uuid.uuid4(),
        doc_type=SYN_MONEY,
        capability="invoice.post",
        lines=[Line(world.batch_a, world.pharmacy, "10", "receipt", "0.10")],
        entries=[Entry(world.purchases, debit=lcu(100)), Entry(world.payable, credit=lcu(100))],
        owe=[Owe(supplier, lcu(100))],
        pay=[Pay(supplier, lcu(60))],
        created=created,
    )
    post_reference(
        world.ctx(),
        uuid.uuid4(),
        doc_type=SYN_MONEY,
        capability="invoice.post",
        lines=[Line(world.batch_a, world.pharmacy, "-3", "issue")],
        apply=[Apply(created.settlements[0], [(created.obligations[0], lcu(60))])],
    )
    return created


def _past_the_ledger(world: StockWorld, write: Any) -> None:
    """Run ``write(posting, document)`` inside a command that opened ``document``, so rows
    written past the ledger reach the deferred checks: since operations 0006 a document whose
    command committed refuses them at insert (kernel follow-up, G02-21)."""

    def body(posting: Posting) -> dict[str, Any]:
        document = posting.open_document(
            SYN_MONEY, source_kind="syn.raw", source_id=uuid.uuid4(), reason="SYN raw rows"
        )
        write(posting, document)
        return {}

    run_command(
        world.ctx(),
        operation="syn.raw",
        key=uuid.uuid4(),
        payload={},
        capabilities=("invoice.post",),
        classification="finance",
        body=body,
    )


@pytest.mark.parametrize("table", APPEND_ONLY)
def test_the_runtime_role_cannot_update_delete_or_truncate_append_only_rows(
    posted: Created, table: str
) -> None:
    key = "key" if table == "clinic_operations_operationrecord" else "id"
    for statement in (
        f"UPDATE {table} SET {key} = {key}",  # noqa: S608 - fixed test table names
        f"DELETE FROM {table}",  # noqa: S608
        f"TRUNCATE {table}",
    ):
        with pytest.raises(ProgrammingError, match="permission denied"):
            _execute(statement)


@pytest.mark.parametrize("table", LOCKABLE)
def test_lockable_rows_refuse_deletion_and_identity_changes(posted: Created, table: str) -> None:
    with pytest.raises(ProgrammingError, match="permission denied"):
        _execute(f"DELETE FROM {table}")  # noqa: S608
    with pytest.raises(IntegrityError, match=r"^clinic: "):
        # Every guard refuses a changed primary key, so one statement covers all of them.
        _execute(f"UPDATE {table} SET id = gen_random_uuid()")  # noqa: S608


@pytest.mark.parametrize(
    ("statement", "message"),
    [
        ("UPDATE clinic_inventory_stocklayer SET unit_cost = 9", "only a layer's remaining"),
        ("UPDATE clinic_inventory_stockscope SET last_sequence = 0", "sequence only grows"),
        ("UPDATE clinic_finance_obligation SET amount_minor = 1", "append-only"),
        ("UPDATE clinic_finance_account SET category = 'cash'", "keeps its code"),
        ("UPDATE clinic_operations_posteddocument SET reason = 'x'", "append-only"),
        ("UPDATE clinic_operations_documentcounter SET last_value = 0", "never reused"),
    ],
)
def test_posted_values_never_change(posted: Created, statement: str, message: str) -> None:
    with pytest.raises(IntegrityError, match=message):
        _execute(statement)


def test_every_guard_trigger_is_enabled_for_every_role() -> None:
    enabled = dict(
        _rows(
            "SELECT c.relname, count(*) FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid"
            " WHERE NOT t.tgisinternal AND t.tgenabled = 'O' AND t.tgname LIKE 'clinic_%%'"
            " GROUP BY c.relname"
        )
    )
    for table in [*APPEND_ONLY, *LOCKABLE, "clinic_catalogue_item"]:
        assert enabled.get(table, 0) >= 1, table


@pytest.mark.parametrize(
    "statement",
    [
        "CREATE TABLE syn_intruder (id int)",
        "ALTER TABLE clinic_inventory_stockmovement DISABLE TRIGGER USER",
        "DROP TRIGGER clinic_inventory_stockmovement_append_only ON clinic_inventory_stockmovement",
        "ALTER TABLE clinic_finance_journal DROP CONSTRAINT finance_journal_document_purpose",
        "CREATE OR REPLACE FUNCTION clinic_refuse_change() RETURNS trigger LANGUAGE plpgsql"
        " AS $$ BEGIN RETURN NEW; END $$",
    ],
)
def test_the_runtime_role_cannot_alter_the_schema(statement: str) -> None:
    with pytest.raises(ProgrammingError):
        _execute(statement)


def test_the_migrator_owns_every_table_and_function() -> None:
    migrator = settings.DATABASES["migrator"]["USER"]
    owners = _rows(
        "SELECT DISTINCT tableowner::text FROM pg_tables WHERE schemaname = 'public'"
        " UNION SELECT DISTINCT pg_get_userbyid(p.proowner)::text FROM pg_proc p"
        " JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = 'public'"
    )
    assert owners == [(migrator,)]


def test_public_may_execute_no_function_and_the_runtime_role_only_the_check_helpers() -> None:
    functions = _rows(
        "SELECT p.proname, p.proacl IS NULL,"
        " EXISTS (SELECT 1 FROM aclexplode(COALESCE(p.proacl, acldefault('f', p.proowner))) a"
        "         WHERE a.grantee = 0 AND a.privilege_type = 'EXECUTE'),"
        " has_function_privilege(current_user, p.oid, 'EXECUTE')"
        " FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace"
        " WHERE n.nspname = 'public'"
    )
    assert len(functions) >= 15
    assert [name for name, default_acl, _, _ in functions if default_acl] == []
    assert [name for name, _, public, _ in functions if public] == []
    assert {name for name, _, _, runtime in functions if runtime} == CHECK_HELPERS


def test_default_privileges_are_stated_for_the_migrator() -> None:
    migrator = str(settings.DATABASES["migrator"]["USER"])
    runtime = settings.DATABASES["default"]["USER"]
    defaults = {
        kind: acl
        for kind, acl in _rows(
            "SELECT d.defaclobjtype::text, d.defaclacl::text FROM pg_default_acl d"
            " WHERE pg_get_userbyid(d.defaclrole) = %s",
            [migrator],
        )
    }
    # Functions: only the owner (no "=X/" entry for PUBLIC).
    assert defaults["f"] == "{" + migrator + "=X/" + migrator + "}"
    assert f"{runtime}=arwd/{migrator}" in str(defaults["r"])
    assert f"{runtime}=rU/{migrator}" in str(defaults["S"])


def test_an_unbalanced_journal_written_past_the_ledger_fails_the_deferred_check(
    world: StockWorld, posted: Created
) -> None:
    # Changed (kernel follow-up, G02-21): written under a document its command just opened;
    # under a committed one the insert is refused first (test_rows_reach_only_open_documents).
    account = JournalLine.objects.values_list("account_id", flat=True).first()
    assert account is not None

    def write(posting: Posting, document: PostedDocument) -> None:
        journal = Journal.objects.create(
            document=document,
            purpose="raw",
            revision=1,
            currency_code="LCU",
            posting_date=document.posting_date,
            posted_at=document.posted_at,
        )
        JournalLine.objects.create(
            journal=journal, line_no=1, account_id=account, debit_minor=5, currency_code="LCU"
        )

    with pytest.raises(IntegrityError, match="unbalanced"):
        _past_the_ledger(world, write)


def test_a_row_in_another_currency_is_refused_at_once(posted: Created) -> None:
    document = PostedDocument.objects.order_by("number").first()
    assert document is not None
    with pytest.raises(IntegrityError, match="not the configured currency"), transaction.atomic():
        Journal.objects.create(
            document=document,
            purpose="raw",
            revision=1,
            currency_code="PKR",
            posting_date=document.posting_date,
            posted_at=document.posted_at,
        )


def test_allocations_written_past_the_ledger_are_still_checked(
    world: StockWorld, posted: Created
) -> None:
    # Changed (kernel follow-up, G02-21): the raw rows are written under a document their
    # command just opened, as in the unbalanced-journal test above.
    settlement, obligation = posted.settlements[0], posted.obligations[0]

    def over(posting: Posting, document: PostedDocument) -> None:
        # The obligation has 40 left and the settlement nothing: 41 exceeds both.
        Allocation.objects.create(
            document=document,
            settlement=settlement,
            obligation=obligation,
            amount_minor=41,
            currency_code="LCU",
        )

    with pytest.raises(IntegrityError, match="would be allocated 101 of 100"):
        _past_the_ledger(world, over)

    def stranger(posting: Posting, document: PostedDocument) -> None:
        other = Obligation.objects.create(
            document=document,
            kind="supplier_invoice",
            counterparty_kind="supplier",
            counterparty_id=uuid.uuid4(),
            amount_minor=10,
            currency_code="LCU",
        )
        Allocation.objects.create(
            document=document,
            settlement=settlement,
            obligation=other,
            amount_minor=1,
            currency_code="LCU",
        )

    with pytest.raises(IntegrityError, match="one counterparty"):
        _past_the_ledger(world, stranger)


def test_frozen_item_units_and_used_pack_versions_refuse_bulk_updates(world: StockWorld) -> None:
    pack = UnitConversion.objects.get(item=world.item, unit_label="strip")
    assert pack.frozen_at is None
    post_reference(
        world.ctx(),
        uuid.uuid4(),
        lines=[Line(world.batch_a, world.pharmacy, "10", "receipt", conversion=pack)],
    )
    pack.refresh_from_db()
    assert pack.frozen_at is not None
    with pytest.raises(IntegrityError, match="units are fixed"), transaction.atomic():
        Item.objects.filter(pk=world.item.pk).update(base_unit="ml")
    with pytest.raises(IntegrityError, match="never changes"), transaction.atomic():
        UnitConversion.objects.filter(pk=pack.pk).update(numerator=Decimal("20"))
    with pytest.raises(IntegrityError, match="units are fixed"):
        _execute("DELETE FROM clinic_catalogue_item WHERE id = %s", [str(world.item.pk)])
    # The display name is not a frozen field.
    Item.objects.filter(pk=world.item.pk).update(display_name="SYN Paracetamol renamed")
    assert StockLayer.objects.count() == 1


# --- review round 1 (R1, R2, R3, R9) ----------------------------------------------------------


def test_the_runtime_role_cannot_create_a_temporary_table_to_shadow_a_guarded_one() -> None:
    with pytest.raises(ProgrammingError, match="permission denied"):
        _execute("CREATE TEMP TABLE clinic_operations_periodcontrol (closed_through date)")
    settings_by_function = _rows(
        "SELECT p.proname, array_to_string(p.proconfig, ';') FROM pg_proc p"
        " JOIN pg_namespace n ON n.oid = p.pronamespace"
        " WHERE n.nspname = 'public' AND p.proname LIKE 'clinic_%%'"
    )
    assert len(settings_by_function) >= 20
    assert [
        name
        for name, config in settings_by_function
        if config != "search_path=pg_catalog, public, pg_temp"
    ] == []


def test_a_layer_allocation_written_on_its_own_fails_the_deferred_check(
    world: StockWorld,
) -> None:
    post_reference(world.ctx(), uuid.uuid4(), lines=[Line(world.batch_a, world.pharmacy, "10")])
    issue = post_reference(
        world.ctx(), uuid.uuid4(), lines=[Line(world.batch_a, world.pharmacy, "-3", "issue")]
    )
    movement = StockMovement.objects.get(document_id=issue.document_id)
    layer = StockLayer.objects.get()
    # Changed (kernel follow-up, G02-21): under the committed issue both rows are refused at
    # insert now; the deferred checks are shown on an issue movement its command just wrote.
    rows = (
        lambda: LayerAllocation.objects.create(movement=movement, layer=layer, quantity=1),
        lambda: StockLayer.objects.create(
            created_by=movement, batch=world.batch_a, location=world.pharmacy,
            original=Decimal("5"), remaining=Decimal("5"), origin_date=layer.origin_date,
            origin_sequence=9,
        ),
    )  # fmt: skip
    for row in rows:
        with pytest.raises(IntegrityError, match="committed by an earlier command"):
            with transaction.atomic():
                row()

    def issued(posting: Posting, document: PostedDocument) -> StockMovement:
        line = stock.StockLine(1, "issue", world.batch_a, world.pharmacy, "-1")
        return stock.post_lines(posting, document, [line])[0]

    def extra_allocation(posting: Posting, document: PostedDocument) -> None:
        LayerAllocation.objects.create(
            movement=issued(posting, document), layer=layer, quantity=Decimal("5")
        )
        assert stock.verify_projections() != []

    with pytest.raises(IntegrityError, match="does not match its layer"):
        _past_the_ledger(world, extra_allocation)

    def later_layer(posting: Posting, document: PostedDocument) -> None:
        # A layer attached to an issue movement.
        StockLayer.objects.create(
            created_by=issued(posting, document),
            batch=world.batch_a,
            location=world.pharmacy,
            original=Decimal("5"),
            remaining=Decimal("5"),
            origin_date=layer.origin_date,
            origin_sequence=9,
        )
        assert stock.verify_projections() != []

    with pytest.raises(IntegrityError, match=r"^clinic: "):
        _past_the_ledger(world, later_layer)


def test_nothing_is_added_under_a_document_in_a_closed_period_or_off_its_date(
    world: StockWorld,
) -> None:
    old = post_reference(
        world.ctx(),
        uuid.uuid4(),
        lines=[Line(world.batch_a, world.pharmacy, "1")],
        posting_date=date(2026, 11, 1),
    )
    today = post_reference(
        world.ctx(), uuid.uuid4(), lines=[Line(world.batch_a, world.pharmacy, "1")]
    )
    periods.close_period(
        Authority(world.poster, mfa_verified=True, at=world.ctx().at),
        through=date(2026, 11, 1),
        reason="SYN close",
    )
    for document_id, dated, message in (
        (old.document_id, date(2026, 11, 1), "closed through"),
        (today.document_id, date(2026, 11, 2), "dated on its document"),
    ):
        with pytest.raises(IntegrityError, match=message), transaction.atomic():
            Journal.objects.create(
                document_id=document_id,
                purpose="raw",
                revision=1,
                currency_code="LCU",
                posting_date=dated,
                posted_at=world.ctx().at,
            )
    with pytest.raises(IntegrityError, match="closed through"), transaction.atomic():
        Obligation.objects.create(
            document_id=old.document_id,
            kind="supplier_invoice",
            counterparty_kind="supplier",
            counterparty_id=uuid.uuid4(),
            amount_minor=1,
            currency_code="LCU",
        )


def _closed_issue_and_journal(world: StockWorld) -> tuple[StockMovement, Journal]:
    """A receipt, an issue and a balanced journal dated 1 November, then that date closed."""
    post_reference(
        world.ctx(),
        uuid.uuid4(),
        lines=[Line(world.batch_a, world.pharmacy, "10", "receipt", "1.00")],
        posting_date=date(2026, 11, 1),
    )
    issue = post_reference(
        world.ctx(),
        uuid.uuid4(),
        lines=[Line(world.batch_a, world.pharmacy, "-5", "issue")],
        doc_type=SYN_MONEY,
        capability="invoice.post",
        entries=[Entry(world.purchases, debit=lcu(500)), Entry(world.payable, credit=lcu(500))],
        posting_date=date(2026, 11, 1),
    )
    periods.close_period(
        Authority(world.poster, mfa_verified=True, at=world.ctx().at),
        through=date(2026, 11, 1),
        reason="SYN close",
    )
    return (
        StockMovement.objects.get(document_id=issue.document_id),
        Journal.objects.get(document_id=issue.document_id),
    )


def test_balanced_lines_cannot_be_added_to_a_closed_period_journal(world: StockWorld) -> None:
    """Root gate G02-01, journal case: two lines that keep the journal balanced."""
    _, journal = _closed_issue_and_journal(world)
    lines = [
        JournalLine(
            journal=journal,
            line_no=line_no,
            account=world.purchases if debit else world.payable,
            debit_minor=debit,
            credit_minor=credit,
            currency_code="LCU",
        )
        for line_no, (debit, credit) in enumerate([(70, 0), (0, 70)], start=10)
    ]
    with pytest.raises(IntegrityError, match="closed through"), transaction.atomic():
        JournalLine.objects.bulk_create(lines)
    assert JournalLine.objects.filter(journal=journal).count() == 2


def test_a_closed_period_issue_cannot_be_given_a_new_layer_or_allocation(
    world: StockWorld,
) -> None:
    """Root gate G02-01, stock case: a layer created by the closed issue, an allocation of it
    and its remainder lowered would keep every equation while rewriting the closed period."""
    movement, _ = _closed_issue_and_journal(world)
    with pytest.raises(IntegrityError, match="closed through"), transaction.atomic():
        StockLayer.objects.create(
            created_by=movement,
            batch=world.batch_a,
            location=world.pharmacy,
            original=Decimal("2"),
            remaining=Decimal("0"),
            origin_date=date(2026, 11, 1),
            origin_sequence=99,
        )
    open_layer = StockLayer.objects.get()
    with pytest.raises(IntegrityError, match="closed through"), transaction.atomic():
        LayerAllocation.objects.create(movement=movement, layer=open_layer, quantity=Decimal("1"))
    with pytest.raises(IntegrityError, match="closed through"), transaction.atomic():
        DocumentDependency.objects.create(
            dependent_id=movement.document_id,
            depends_on_id=movement.document_id,
            kind="syn",
        )
    assert stock.verify_projections() == []


def test_a_batch_with_movements_keeps_its_item(world: StockWorld) -> None:
    """Root gate G02-05: moving the batch to another item would strand its balances."""
    other = catalogue.create_item(
        Authority(world.poster, mfa_verified=True, at=world.ctx().at),
        sku=f"SYN-{random_tag(8)}",
        display_name=f"SYN Other {random_tag(6)}",
        strength_text="5 mg",
        dosage_form="tablet",
        base_unit="tablet",
        quantum="1",
        pack_label="strip",
        units_per_pack="10",
        effective_from=date(2026, 1, 1),
    )
    Batch.objects.filter(pk=world.batch_b.pk).update(item=other)  # no movements yet
    Batch.objects.filter(pk=world.batch_b.pk).update(item=world.item)
    post_reference(world.ctx(), uuid.uuid4(), lines=[Line(world.batch_a, world.pharmacy, "2")])
    with pytest.raises(IntegrityError, match="keeps its item"), transaction.atomic():
        Batch.objects.filter(pk=world.batch_a.pk).update(item=other)
    assert stock.verify_projections() == []


def test_the_ledgers_write_only_under_documents_the_command_opened(world: StockWorld) -> None:
    earlier = post_reference(
        world.ctx(), uuid.uuid4(), lines=[Line(world.batch_a, world.pharmacy, "1")]
    )
    document = PostedDocument.objects.get(pk=earlier.document_id)

    def body(posting: Posting) -> dict[str, Any]:
        posting.open_document(SYN_STOCK, source_kind="syn.append", source_id=uuid.uuid4())
        stock.post_lines(
            posting,
            document,
            [stock.StockLine(1, "receipt", world.batch_a, world.pharmacy, "5")],
        )
        return {}

    with pytest.raises(RuntimeError, match="not opened by this command"):
        run_command(
            world.ctx(),
            operation="syn.append",
            key=uuid.uuid4(),
            payload={},
            capabilities=("receipt.post",),
            classification="stock",
            body=body,
        )
    assert StockMovement.objects.filter(document=document).count() == 1


def test_a_reversal_of_a_reversal_is_refused_by_the_database(world: StockWorld) -> None:
    receipt = post_reference(
        world.ctx(), uuid.uuid4(), lines=[Line(world.batch_a, world.pharmacy, "1")]
    )
    reversal = PostedDocument.objects.get(
        pk=reverse_document(
            world.ctx(), key=uuid.uuid4(), document_id=receipt.document_id, reason="SYN"
        ).document_id
    )
    forged = PostedDocument.objects.get(pk=reversal.pk)
    forged.pk = uuid.uuid4()
    forged.number = "REV-999999"
    forged.source_id = reversal.pk
    forged.reversal_of = reversal
    with pytest.raises(IntegrityError, match="reverses one original"), transaction.atomic():
        forged.save(force_insert=True)
