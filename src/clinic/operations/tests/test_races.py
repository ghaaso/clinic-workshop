"""Two-connection races with real commits (G01-22; T05, T10, T18 as far as S02 reaches).

Each test commits on two database connections through ``committed_db`` and the race harness in
``clinic.operations.testing``. ``second_was_blocked`` is timing evidence that the second call
waited for the first one's lock on this machine (it was still running after the wait); the
outcomes asserted afterwards do not depend on timing. These tests are not a proof that no other
interleaving exists, and they say nothing about production load.
"""

from __future__ import annotations

import threading
import time
import uuid
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from django.db import IntegrityError, OperationalError, transaction

from clinic.catalogue import services as catalogue
from clinic.catalogue.models import Item
from clinic.finance import ledger as finance
from clinic.finance.models import Allocation, Obligation, Settlement
from clinic.identity.permissions import Authority
from clinic.identity.testing import Clock
from clinic.inventory import ledger as stock
from clinic.inventory import services as inventory
from clinic.inventory.models import Batch, StockScope
from clinic.operations import drafts, faults, jobs, periods
from clinic.operations.kernel import (
    DocumentType,
    Posting,
    key_in_flight,
    register_document_type,
    run_command,
)
from clinic.operations.models import ImportBatch, ImportRow, Job, PeriodClose, PostedDocument
from clinic.operations.testing import (
    SYN_MONEY,
    SYN_STOCK,
    Apply,
    Created,
    Line,
    Move,
    Owe,
    Pay,
    StockWorld,
    _cleanup,
    _snapshot,
    build_world,
    hold_then_race,
    lcu,
    make_poster,
    post_reference,
    run_concurrently,
)
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.serial

# A second finance type for raw-row races, so two commands share no number counter (D02-32).
SYN_MONEY_RAW = register_document_type(
    DocumentType("syn.money_raw", "SYX", "finance", None, label="SYN raw money posting")
)


@pytest.fixture
def committed_world(committed_db: None, frozen_clock: Clock) -> StockWorld:
    return build_world(make_poster(at=frozen_clock.now()), frozen_clock.now())


def _code(error: BaseException | None) -> ErrorCode | None:
    return error.code if isinstance(error, ClinicError) else None


def _receive(world: StockWorld, qty: str) -> None:
    post_reference(world.ctx(), uuid.uuid4(), lines=[Line(world.batch_a, world.pharmacy, qty)])


def test_the_same_key_sent_twice_at_once_posts_once_and_replays_once(
    committed_world: StockWorld,
) -> None:
    world, key, source = committed_world, uuid.uuid4(), uuid.uuid4()

    def send() -> Any:
        return post_reference(
            world.ctx(), key, lines=[Line(world.batch_a, world.pharmacy, "5")], source_id=source
        )

    race = hold_then_race(send, send)
    assert race.first.error is None and race.second.error is None
    assert (race.first.result.replayed, race.second.result.replayed) == (False, True)
    assert race.second.result.document_id == race.first.result.document_id
    assert PostedDocument.objects.filter(operation_key=key).count() == 1
    assert stock.on_hand(world.batch_a, world.pharmacy) == Decimal("5")
    assert race.second_was_blocked


def test_a_key_held_by_a_running_command_is_in_flight(committed_world: StockWorld) -> None:
    world, key = committed_world, uuid.uuid4()

    def send() -> Any:
        return post_reference(world.ctx(), key, lines=[Line(world.batch_a, world.pharmacy, "1")])

    race = hold_then_race(send, lambda: key_in_flight(key, world.poster))
    assert (race.second.result, race.second_was_blocked) == (True, False)
    assert key_in_flight(key, world.poster) is False


def test_another_sender_never_sees_a_running_command_under_the_same_key(
    committed_world: StockWorld,
) -> None:
    """Root gate G02-09 (R7): with the key-only lock this answered (True, True)."""
    world, key = committed_world, uuid.uuid4()
    other = make_poster("syn-other", at=world.ctx().at)

    def send() -> Any:
        return post_reference(world.ctx(), key, lines=[Line(world.batch_a, world.pharmacy, "1")])

    race = hold_then_race(
        send, lambda: (key_in_flight(key, other), key_in_flight(key, world.poster))
    )
    assert race.first.error is None
    assert race.second.result == (False, True)


class _SerializationFailure(Exception):
    sqlstate = "40001"


def test_a_retried_attempt_reports_only_the_rows_it_committed(committed_world: StockWorld) -> None:
    """Root gate G02-09 (R11): the first attempt's obligation is rolled back with it, so the
    reference command's holder must not keep it."""
    world, created = committed_world, Created()
    fired: list[str] = []

    def busy_once(reached: str) -> None:
        if reached == "after_audit" and not fired:
            fired.append(reached)
            error = OperationalError("SYN serialization failure")
            error.__cause__ = _SerializationFailure()
            raise error

    with faults.inject(busy_once):
        post_reference(
            world.ctx(),
            uuid.uuid4(),
            doc_type=SYN_MONEY,
            capability="invoice.post",
            owe=[Owe(uuid.uuid4(), lcu(5))],
            created=created,
        )
    assert fired == ["after_audit"]  # one retry happened
    assert len(created.obligations) == 1
    assert Obligation.objects.filter(pk=created.obligations[0].pk).exists()


def test_the_last_unit_goes_to_one_issue_and_the_other_is_refused(
    committed_world: StockWorld,
) -> None:
    world = committed_world
    _receive(world, "1")

    def issue(doc_type: DocumentType, capability: str) -> Any:
        # Two document types: the commands share no number counter row, so the second waits
        # on the stock locks only (root gate G02-02).
        return lambda: post_reference(
            world.ctx(),
            uuid.uuid4(),
            lines=[Line(world.batch_a, world.pharmacy, "-1", "issue")],
            doc_type=doc_type,
            capability=capability,
        )

    race = hold_then_race(issue(SYN_STOCK, "receipt.post"), issue(SYN_MONEY, "invoice.post"))
    assert race.first.error is None
    assert _code(race.second.error) is ErrorCode.INSUFFICIENT_STOCK
    assert stock.on_hand(world.batch_a, world.pharmacy) == Decimal("0")
    assert stock.verify_projections() == []
    # This proves serialization on the scope row, not lock_scopes' explicit FOR UPDATEs: the test
    # still passes with the scope, balance and layer FOR UPDATEs removed (round 2, experiments
    # E1a and E1b). The scope row is committed and the first command updates it, so the second
    # also waits without the explicit lock (in lock_scopes' insert of the existing row or at the
    # sequence update; which one was not traced).
    assert race.second_was_blocked


def _due_and_two_payments(world: StockWorld) -> Created:
    supplier, created = uuid.uuid4(), Created()
    post_reference(
        world.ctx(),
        uuid.uuid4(),
        doc_type=SYN_MONEY,
        capability="invoice.post",
        owe=[Owe(supplier, lcu(100))],
        pay=[Pay(supplier, lcu(100)), Pay(supplier, lcu(100))],
        created=created,
    )
    return created


def test_two_payments_cannot_both_settle_the_same_amount_due(committed_world: StockWorld) -> None:
    world = committed_world
    created = _due_and_two_payments(world)
    due = created.obligations[0]

    def apply(settlement_index: int, doc_type: DocumentType, capability: str) -> Any:
        # Two document types, so no shared number counter row (root gate G02-02).
        return lambda: post_reference(
            world.ctx(),
            uuid.uuid4(),
            doc_type=doc_type,
            capability=capability,
            apply=[Apply(created.settlements[settlement_index], [(due, lcu(60))])],
        )

    race = hold_then_race(apply(0, SYN_MONEY, "invoice.post"), apply(1, SYN_STOCK, "receipt.post"))
    assert race.first.error is None
    assert _code(race.second.error) is ErrorCode.ALLOCATION_EXCEEDS_DUE
    assert finance.allocated_to(due) == 60
    assert race.second_was_blocked  # waited on the obligation row lock


def test_two_allocations_written_past_the_ledger_cannot_both_commit(
    committed_world: StockWorld,
) -> None:
    """Two raw inserts against one obligation from two settlements. Their foreign-key checks
    take FOR KEY SHARE, which does not conflict with each other, so only the insert trigger's
    FOR UPDATE makes the second wait and its deferred sum check see the first (root gate
    G02-08; against the ledger's own FOR UPDATE the foreign key alone already serializes).

    Changed (kernel follow-up, G02-21): each raw insert is made under a document its own
    command just opened (two document types, so no shared number counter row); a committed
    document refuses such rows at insert since operations 0006."""
    world = committed_world
    created = _due_and_two_payments(world)
    due = created.obligations[0]

    def raw(settlement: Settlement, doc_type: DocumentType) -> Any:
        def body(posting: Posting) -> dict[str, Any]:
            document = posting.open_document(
                doc_type, source_kind="syn.raw", source_id=uuid.uuid4(), reason="SYN raw"
            )
            Allocation.objects.create(
                document=document,
                settlement=settlement,
                obligation=due,
                amount_minor=60,
                currency_code="LCU",
            )
            return {}

        def write() -> None:
            run_command(
                world.ctx(),
                operation="syn.raw_allocation",
                key=uuid.uuid4(),
                payload={},
                capabilities=("invoice.post",),
                classification="finance",
                body=body,
            )

        return write

    race = hold_then_race(
        raw(created.settlements[0], SYN_MONEY), raw(created.settlements[1], SYN_MONEY_RAW)
    )
    assert race.first.error is None
    assert isinstance(race.second.error, IntegrityError)
    assert "would be allocated 120 of 100" in str(race.second.error)
    assert finance.allocated_to(due) == 60
    assert race.second_was_blocked  # the insert trigger locks the obligation FOR UPDATE


def test_two_workers_never_claim_the_same_job(committed_db: None, frozen_clock: Clock) -> None:
    at = frozen_clock.now()
    for kind in ("syn.a", "syn.b"):
        jobs.enqueue(kind, at=at)
    race = hold_then_race(lambda: jobs.claim("w1", at=at), lambda: jobs.claim("w2", at=at))
    assert not race.second_was_blocked  # SKIP LOCKED passes over the held row
    first, second = race.first.result, race.second.result
    assert first is not None and second is not None and first.pk != second.pk
    assert sorted(Job.objects.values_list("lease_owner", flat=True)) == ["w1", "w2"]


def _deadlocking_bodies(world: StockWorld) -> tuple[Any, Any, dict[str, int]]:
    """Two commands that lock two scope rows in opposite orders on their first attempt."""
    scopes = sorted(
        str(s.pk)
        for s in (
            StockScope.objects.create(item=world.item, location=world.pharmacy),
            StockScope.objects.create(item=world.item, location=world.hold),
        )
    )
    barrier = threading.Barrier(2, timeout=10)
    attempts = {"a": 0, "b": 0}

    def command(name: str, order: list[str]) -> Any:
        def body(posting: Posting) -> dict[str, Any]:
            attempts[name] += 1
            StockScope.objects.select_for_update().get(pk=order[0])
            if attempts[name] == 1:
                barrier.wait()
            StockScope.objects.select_for_update().get(pk=order[1])
            # The document comes last: its number counter is one row both commands lock.
            posting.open_document(SYN_STOCK, source_kind="syn.race", source_id=uuid.uuid4())
            return {"attempt": attempts[name]}

        return lambda: run_command(
            world.ctx(),
            operation="syn.race",
            key=uuid.uuid4(),
            payload={"name": name},
            capabilities=("receipt.post",),
            classification="stock",
            body=body,
        )

    return command("a", scopes), command("b", scopes[::-1]), attempts


def test_a_deadlock_victim_is_retried_when_the_command_owns_its_transaction(
    committed_world: StockWorld,
) -> None:
    first, second, attempts = _deadlocking_bodies(committed_world)
    one, two = run_concurrently(first, second)
    assert one.error is None and two.error is None
    assert sorted(attempts.values()) == [1, 2]  # exactly one was the victim and retried


def test_a_deadlock_victim_inside_an_outer_transaction_is_reported_busy(
    committed_world: StockWorld,
) -> None:
    first, second, _ = _deadlocking_bodies(committed_world)

    def outer(fn: Any) -> Any:
        def run() -> Any:
            with transaction.atomic():
                return fn()

        return run

    one, two = run_concurrently(outer(first), outer(second))
    codes = sorted(str(_code(runner.error)) for runner in (one, two))
    assert codes == ["None", "RETRYABLE_BUSY"]  # one committed, the victim is reported busy


def test_lines_and_a_transfer_in_one_command_take_their_stock_locks_in_one_batch(
    committed_world: StockWorld,
) -> None:
    """Review R5: A receives at the pharmacy and moves pharmacy to HOLD while B receives at HOLD
    and moves HOLD to the pharmacy. Locked per call, each would hold one end and wait for the
    other (a deadlock, then a retry); locked up front, one waits and neither is retried."""
    world = committed_world
    attempts = {"a": 0, "b": 0}

    def command(name: str, here: Any, there: Any, doc_type: Any, capability: str) -> Any:
        paused = threading.Event()

        def hook(reached: str) -> None:
            if reached == "after_document":
                attempts[name] += 1
            elif reached == "after_movements" and not paused.is_set():
                paused.set()
                time.sleep(0.5)  # the other command now reaches its own locks

        def run() -> Any:
            with faults.inject(hook):
                return post_reference(
                    world.ctx(),
                    uuid.uuid4(),
                    lines=[Line(world.batch_a, here, "5")],
                    move=Move(world.batch_a, here, there, "2"),
                    doc_type=doc_type,
                    capability=capability,
                )

        return run

    one, two = run_concurrently(
        command("a", world.pharmacy, world.hold, SYN_STOCK, "receipt.post"),
        # Another document type, so the two commands do not share a number counter row.
        command("b", world.hold, world.pharmacy, SYN_MONEY, "invoice.post"),
    )
    assert one.error is None and two.error is None
    assert attempts == {"a": 1, "b": 1}
    assert stock.on_hand(world.batch_a, world.pharmacy) == Decimal("5")
    assert stock.on_hand(world.batch_a, world.hold) == Decimal("5")
    assert stock.verify_projections() == []


def test_a_backdated_posting_waits_for_a_close_in_flight_and_is_then_refused(
    committed_world: StockWorld,
) -> None:
    """Root gate G02-06: the close of 2 November is uncommitted while a posting dated 2 November
    arrives. Without the FOR SHARE read of the period control (service and trigger), the
    posting would read the old boundary and land in the period being closed."""
    world = committed_world
    authority = Authority(world.poster, mfa_verified=True, at=world.ctx().at)
    race = hold_then_race(
        lambda: periods.close_period(authority, through=date(2026, 11, 2), reason="SYN close"),
        lambda: post_reference(
            world.ctx(),
            uuid.uuid4(),
            lines=[Line(world.batch_a, world.pharmacy, "1")],
            posting_date=date(2026, 11, 2),
        ),
    )
    assert race.first.error is None
    assert _code(race.second.error) is ErrorCode.PERIOD_CLOSED
    assert not PostedDocument.objects.filter(posting_date=date(2026, 11, 2)).exists()
    assert race.second_was_blocked  # waited on the close's FOR UPDATE of the control row


def test_the_committed_database_is_returned_to_its_state_before_a_close(
    committed_world: StockWorld,
) -> None:
    """Root gate V1: a committed close changes the period-control row, which exists before any
    test (operations 0005). The cleanup writes it back and deletes the close, so a later test
    sees the boundary it started with, whatever order the files run in."""
    world = committed_world
    boundary, closes = periods.closed_through(), PeriodClose.objects.count()
    before = _snapshot()
    authority = Authority(world.poster, mfa_verified=True, at=world.ctx().at)
    periods.close_period(authority, through=date(2026, 11, 2), reason="SYN close")
    assert periods.closed_through() == date(2026, 11, 2)
    _cleanup(before)
    assert periods.closed_through() == boundary
    assert PeriodClose.objects.count() == closes
    assert _snapshot() == before


def test_a_row_added_while_its_import_is_being_abandoned_waits_and_is_refused(
    committed_world: StockWorld,
) -> None:
    """Root gate V3: the import-row trigger reads the batch FOR SHARE, so a row change waits for
    the transaction that holds the draft and then sees it abandoned."""
    world, at = committed_world, committed_world.ctx().at
    batch = ImportBatch.objects.create(
        kind="opening_stock",
        source_name="SYN-opening.csv",
        source_sha256=uuid.uuid4().hex * 2,
        mapping_version="SYN-1",
        created_by=world.poster,
        created_at=at,
        updated_at=at,
    )
    race = hold_then_race(
        lambda: drafts.abandon(drafts.lock_draft(ImportBatch, batch.pk, 1), at=at, reason="SYN"),
        lambda: ImportRow.objects.create(batch=batch, row_number=1, source_key="SYN-1"),
    )
    assert race.first.error is None
    assert isinstance(race.second.error, IntegrityError)
    assert "do not change" in str(race.second.error)
    assert not ImportRow.objects.filter(batch=batch).exists()
    assert race.second_was_blocked  # waited on the abandon's FOR UPDATE of the batch


# --- S01 locks under real concurrency (G01-22) -------------------------------------------------


def test_two_editors_of_one_item_version_cannot_both_win(committed_world: StockWorld) -> None:
    world = committed_world
    item = Item.objects.get(pk=world.item.pk)
    authority = Authority(world.poster, mfa_verified=True, at=world.ctx().at)

    def rename(name: str) -> Any:
        return lambda: catalogue.update_item_identity(
            authority,
            Item.objects.get(pk=item.pk),
            sku=item.sku,
            display_name=name,
            strength_text=item.strength_text,
            dosage_form=item.dosage_form,
            expected_version=item.version,
        )

    race = hold_then_race(rename("SYN Name One"), rename("SYN Name Two"))
    assert race.first.error is None
    assert _code(race.second.error) is ErrorCode.VERSION_CONFLICT
    assert Item.objects.get(pk=item.pk).display_name == "SYN Name One"
    assert race.second_was_blocked  # waited on the item row lock


def test_the_same_lot_with_another_expiry_registered_at_once_is_quarantined(
    committed_world: StockWorld,
) -> None:
    """Only this case depends on the item lock: without it both registrations would read no
    earlier lot and both be verified. The same lot with the same expiry is refused by the
    unique index whether or not the lock exists, so it is not a race test (root gate G02-07)."""
    world = committed_world
    authority = Authority(world.poster, mfa_verified=True, at=world.ctx().at)

    def register(expiry: date) -> Any:
        return lambda: inventory.register_batch(
            authority, world.item, lot="SYN-RACE", expiry_date=expiry, expiry_precision="day"
        )

    race = hold_then_race(register(date(2028, 6, 30)), register(date(2028, 1, 31)))
    assert race.first.error is None and race.first.result.provenance_status == "verified"
    assert race.second.result.provenance_status == "quarantined"
    assert Batch.objects.filter(item=world.item, lot="SYN-RACE").count() == 2
    assert race.second_was_blocked  # waited on the item row lock
