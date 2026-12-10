"""The command kernel: idempotency (T05), atomic rollback after each write (T13), audit.

Expected values are written out by hand from the synthetic inputs, never recomputed with the
code under test.
"""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal
from typing import Any

import pytest

from clinic.finance.ledger import Entry
from clinic.finance.models import Allocation, Journal, JournalLine
from clinic.identity.models import User
from clinic.identity.testing import Clock
from clinic.inventory.models import (
    LayerAllocation,
    StockBalance,
    StockLayer,
    StockMovement,
    StockScope,
)
from clinic.operations import faults
from clinic.operations.kernel import key_in_flight, payload_hash
from clinic.operations.models import (
    AuditEvent,
    DocumentCounter,
    OperationRecord,
    PostedDocument,
)
from clinic.operations.testing import (
    SYN_MONEY,
    SYN_PAY,
    Apply,
    Created,
    Line,
    Owe,
    Pay,
    StockWorld,
    context_for,
    lcu,
    post_reference,
)
from clinic.shared.errors import ClinicError, ErrorCode
from clinic.shared.money import Currency, Money

pytestmark = pytest.mark.django_db


def _receipt(world: StockWorld, qty: str = "100", cost: str | None = "0.25") -> list[Line]:
    return [Line(world.batch_a, world.pharmacy, qty, "receipt", cost)]


def _counts() -> dict[str, int]:
    return {
        "documents": PostedDocument.objects.count(),
        "movements": StockMovement.objects.count(),
        "layers": StockLayer.objects.count(),
        "allocations": LayerAllocation.objects.count(),
        "journals": Journal.objects.count(),
        "lines": JournalLine.objects.count(),
        "audit": AuditEvent.objects.filter(outcome="ok").count(),
        "records": OperationRecord.objects.count(),
        "scopes": StockScope.objects.count(),
        "balances": StockBalance.objects.count(),
        "counters": DocumentCounter.objects.count(),
    }


def test_a_posting_writes_document_movement_layer_balance_audit_and_record(
    world: StockWorld,
) -> None:
    key = uuid.uuid4()
    outcome = post_reference(world.ctx(), key, lines=_receipt(world))
    assert outcome.replayed is False
    assert outcome.document_number == "SYS-000001"
    document = PostedDocument.objects.get(pk=outcome.document_id)
    assert document.posted_by == world.poster
    assert document.posting_date.isoformat() == "2026-11-03"
    assert document.status == "posted"
    movement = StockMovement.objects.get(document=document)
    assert movement.delta == Decimal("100")
    assert movement.sequence == 1
    layer = StockLayer.objects.get(created_by=movement)
    assert (layer.original, layer.remaining, layer.unit_cost) == (
        Decimal("100"),
        Decimal("100"),
        Decimal("0.25"),
    )
    balance = StockBalance.objects.get(batch=world.batch_a, location=world.pharmacy)
    assert (balance.quantity, balance.last_sequence) == (Decimal("100"), 1)
    event = AuditEvent.objects.get(document=document)
    assert (event.action, event.outcome, event.classification) == ("syn.stock.post", "ok", "stock")
    assert event.operation_key == key
    record = OperationRecord.objects.get(pk=key)
    assert record.document == document
    assert record.result == {"movements": 1}


def test_the_same_key_and_content_returns_the_committed_result_once(world: StockWorld) -> None:
    key = uuid.uuid4()
    first = post_reference(world.ctx(), key, lines=_receipt(world), source_id=uuid.UUID(int=7))
    again = post_reference(world.ctx(), key, lines=_receipt(world), source_id=uuid.UUID(int=7))
    assert again.replayed is True
    assert (again.document_id, again.document_number) == (first.document_id, first.document_number)
    assert again.result == {"movements": 1}
    assert StockMovement.objects.count() == 1
    assert StockBalance.objects.get(batch=world.batch_a).quantity == Decimal("100")


def test_the_same_key_with_changed_content_is_a_conflict(world: StockWorld) -> None:
    key = uuid.uuid4()
    post_reference(world.ctx(), key, lines=_receipt(world), source_id=uuid.UUID(int=7))
    with pytest.raises(ClinicError) as raised:
        post_reference(world.ctx(), key, lines=_receipt(world, "99"), source_id=uuid.UUID(int=7))
    assert raised.value.code is ErrorCode.IDEMPOTENCY_CONFLICT
    assert StockBalance.objects.get(batch=world.batch_a).quantity == Decimal("100")


def test_another_persons_key_conflicts_without_revealing_the_result(
    world: StockWorld, frozen_clock: Clock
) -> None:
    from clinic.operations.testing import make_poster

    key = uuid.uuid4()
    post_reference(world.ctx(), key, lines=_receipt(world), source_id=uuid.UUID(int=7))
    other = make_poster("syn-other", at=frozen_clock.now())
    with pytest.raises(ClinicError) as raised:
        post_reference(context_for(other), key, lines=_receipt(world), source_id=uuid.UUID(int=7))
    assert raised.value.code is ErrorCode.IDEMPOTENCY_CONFLICT
    assert "SYS-" not in raised.value.message


def test_a_new_key_cannot_post_the_same_source_document_again(world: StockWorld) -> None:
    source = uuid.uuid4()
    first = post_reference(world.ctx(), uuid.uuid4(), lines=_receipt(world), source_id=source)
    with pytest.raises(ClinicError) as raised:
        post_reference(world.ctx(), uuid.uuid4(), lines=_receipt(world), source_id=source)
    assert raised.value.code is ErrorCode.VERSION_CONFLICT
    assert first.document_number in raised.value.message
    assert StockMovement.objects.count() == 1


def test_payload_hash_is_canonical_and_refuses_floats() -> None:
    a = payload_hash("x", {"qty": Decimal("10"), "b": [1, "s"], "a": None})
    b = payload_hash("x", {"a": None, "b": [1, "s"], "qty": Decimal("10.000000")})
    assert a == b
    assert a != payload_hash("x", {"a": None, "b": [1, "s"], "qty": Decimal("10.5")})
    assert a != payload_hash("y", {"a": None, "b": [1, "s"], "qty": Decimal("10")})
    with pytest.raises(ClinicError) as raised:
        payload_hash("x", {"qty": 1.5})
    assert raised.value.code is ErrorCode.INVALID_VALUE


def test_payload_hash_keeps_distinct_values_distinct() -> None:
    """Root gate G02-12: each pair hashed equally before."""
    pairs: list[tuple[dict[str, Any], dict[str, Any]]] = [
        ({"q": Decimal("1.00000000000000000000000000001")}, {"q": Decimal("1")}),
        ({"q": {"$decimal": "5"}}, {"q": Decimal("5")}),
        ({"d": {"$date": "2026-11-03"}}, {"d": date(2026, 11, 3)}),
        ({"m": Money(5, Currency("LCU", 2))}, {"m": Money(5, Currency("LCU", 3))}),
    ]
    for left, right in pairs:
        assert payload_hash("x", left) != payload_hash("x", right), (left, right)
    with pytest.raises(ClinicError):
        payload_hash("x", {1: "a"})  # type: ignore[dict-item]


def test_an_operation_key_must_be_a_uuid(world: StockWorld) -> None:
    with pytest.raises(ClinicError) as raised:
        post_reference(world.ctx(), "not-a-key", lines=_receipt(world))
    assert raised.value.code is ErrorCode.INVALID_VALUE
    assert PostedDocument.objects.count() == 0


def test_a_refused_command_is_audited_and_writes_nothing(
    world: StockWorld, frozen_clock: Clock
) -> None:
    clerk = User.objects.create_user("syn-clerk", "SYN Clerk", "SYN-password-x1")
    before = _counts()
    with pytest.raises(ClinicError) as raised:
        post_reference(context_for(clerk), uuid.uuid4(), lines=_receipt(world))
    assert raised.value.code is ErrorCode.FORBIDDEN
    assert _counts() == before
    refusal = AuditEvent.objects.get(outcome="denied")
    assert (refusal.actor, refusal.action, refusal.change) == (
        clerk,
        "syn.stock.post",
        {"needs": ["receipt.post"]},
    )


CHECKPOINTS = [
    "after_document",
    "after_movements",
    "after_journal",
    "after_allocations",
    "after_audit",
    "after_operation_record",
    "before_commit",
]


@pytest.mark.parametrize("checkpoint", CHECKPOINTS)
def test_a_failure_after_any_write_rolls_the_whole_command_back(
    world: StockWorld, checkpoint: str
) -> None:
    supplier = uuid.uuid4()
    # Earlier postings: stock on hand, and an invoice and a payment not yet allocated.
    post_reference(world.ctx(), uuid.uuid4(), lines=_receipt(world, "10"))
    earlier = Created()
    post_reference(
        world.ctx(),
        uuid.uuid4(),
        doc_type=SYN_MONEY,
        capability="invoice.post",
        owe=[Owe(supplier, lcu(5000))],
        pay=[Pay(supplier, lcu(2000))],
        entries=[Entry(world.purchases, debit=lcu(5000)), Entry(world.payable, credit=lcu(5000))],
        created=earlier,
    )
    before = _counts()
    key = uuid.uuid4()

    def combined() -> None:
        # One command with every kind of write: two stock lines, a journal, a new obligation
        # and settlement, and an allocation between the earlier ones.
        post_reference(
            world.ctx(),
            key,
            doc_type=SYN_MONEY,
            capability="invoice.post",
            lines=[
                Line(world.batch_a, world.pharmacy, "-4", "issue"),
                Line(world.batch_b, world.pharmacy, "20", "receipt"),
            ],
            entries=[Entry(world.payable, debit=lcu(2000)), Entry(world.cash, credit=lcu(2000))],
            owe=[Owe(supplier, lcu(700))],
            pay=[Pay(supplier, lcu(300))],
            apply=[Apply(earlier.settlements[0], [(earlier.obligations[0], lcu(2000))])],
        )

    with faults.inject(faults.fail_at(checkpoint)), pytest.raises(faults.InjectedFault):
        combined()
    assert _counts() == before
    assert StockBalance.objects.get(batch=world.batch_a).quantity == Decimal("10")
    assert not StockBalance.objects.filter(batch=world.batch_b, quantity__gt=0).exists()
    assert not Allocation.objects.exists()
    # The key is free again: the same command now posts normally.
    combined()
    assert PostedDocument.objects.filter(operation_key=key).count() == 1
    assert StockBalance.objects.get(batch=world.batch_a).quantity == Decimal("6")
    assert Allocation.objects.get().amount_minor == 2000


def test_a_restricted_command_keeps_no_result_in_the_key_record(world: StockWorld) -> None:
    key = uuid.uuid4()
    outcome = post_reference(
        world.ctx(),
        key,
        doc_type=SYN_PAY,
        capability="receipt.post",
        lines=_receipt(world, "1"),
    )
    assert outcome.result == {}
    record = OperationRecord.objects.get(pk=key)
    assert (record.restricted, record.result) == (True, {})
    assert AuditEvent.objects.get(document_id=outcome.document_id).classification == "restricted"


def test_a_key_is_not_in_flight_when_no_command_holds_it(world: StockWorld) -> None:
    assert key_in_flight(uuid.uuid4(), world.poster) is False
