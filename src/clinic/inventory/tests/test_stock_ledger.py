"""The stock ledger (T05, T18 as far as S02 reaches): FIFO layers, transfers, no negative stock.

Quantities and costs below are written out by hand from the synthetic receipts.
"""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal

import pytest
from django.db import IntegrityError, transaction

from clinic.inventory import ledger
from clinic.inventory.models import (
    LayerAllocation,
    StockBalance,
    StockLayer,
    StockMovement,
    StockScope,
)
from clinic.operations.kernel import force_deferred_checks
from clinic.operations.models import DocumentDependency, PostedDocument
from clinic.operations.testing import Line, Move, StockWorld, post_reference
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db


def _post(world: StockWorld, *lines: Line, move: Move | None = None) -> PostedDocument:
    outcome = post_reference(world.ctx(), uuid.uuid4(), lines=list(lines), move=move)
    return PostedDocument.objects.get(pk=outcome.document_id)


def _receive(world: StockWorld, qty: str, cost: str | None) -> PostedDocument:
    return _post(world, Line(world.batch_a, world.pharmacy, qty, "receipt", cost))


def _issue(world: StockWorld, qty: str) -> PostedDocument:
    return _post(world, Line(world.batch_a, world.pharmacy, f"-{qty}", "issue"))


def test_an_issue_consumes_layers_oldest_first_and_depends_on_their_receipts(
    world: StockWorld,
) -> None:
    first = _receive(world, "10", "0.10")
    second = _receive(world, "5", "0.20")
    issue = _issue(world, "12")
    old, new = StockLayer.objects.order_by("origin_sequence")
    assert (old.remaining, new.remaining) == (Decimal("0"), Decimal("3"))
    taken = LayerAllocation.objects.filter(movement__document=issue).order_by(
        "layer__origin_sequence"
    )
    assert [(a.layer_id, a.quantity) for a in taken] == [
        (old.pk, Decimal("10")),
        (new.pk, Decimal("2")),
    ]
    assert set(
        DocumentDependency.objects.filter(dependent=issue).values_list("depends_on_id", flat=True)
    ) == {first.pk, second.pk}
    assert ledger.on_hand(world.batch_a, world.pharmacy) == Decimal("3")
    assert ledger.verify_projections() == []


def test_a_backdated_origin_date_does_not_jump_the_fifo_queue(world: StockWorld) -> None:
    """Root gate G02-03: FIFO by posting sequence; the origin date is recorded, not ranked."""
    _receive(world, "4", "0.10")
    late = _post(
        world,
        Line(world.batch_a, world.pharmacy, "4", "receipt", "0.50", origin_date=date(2025, 1, 1)),
    )
    _issue(world, "3")
    first, second = StockLayer.objects.order_by("origin_sequence")
    assert second.created_by.document_id == late.pk and second.origin_date == date(2025, 1, 1)
    assert (first.remaining, second.remaining) == (Decimal("1"), Decimal("4"))
    with pytest.raises(ClinicError) as future:
        _post(
            world,
            Line(world.batch_a, world.pharmacy, "1", "receipt", origin_date=date(2026, 11, 4)),
        )
    assert future.value.code is ErrorCode.INVALID_VALUE


def test_each_scope_numbers_its_movements_in_commit_order(world: StockWorld) -> None:
    _receive(world, "10", None)
    _issue(world, "4")
    _post(world, Line(world.batch_b, world.pharmacy, "6", "receipt"))
    scope = StockScope.objects.get(item=world.item, location=world.pharmacy)
    assert scope.last_sequence == 3
    assert list(
        StockMovement.objects.filter(scope=scope)
        .order_by("sequence")
        .values_list("sequence", "delta")
    ) == [(1, Decimal("10")), (2, Decimal("-4")), (3, Decimal("6"))]
    assert StockBalance.objects.get(batch=world.batch_b).last_sequence == 3


def test_a_transfer_keeps_each_layers_cost_and_origin_as_child_layers(world: StockWorld) -> None:
    _receive(world, "10", "0.10")
    _receive(world, "5", None)
    document = _post(world, move=Move(world.batch_a, world.pharmacy, world.hold, "12"))
    moves = StockMovement.objects.filter(document=document).order_by("effect")
    assert [(m.effect, m.kind, m.location_id, m.delta) for m in moves] == [
        ("in1", "transfer_in", world.hold.pk, Decimal("10")),
        ("in2", "transfer_in", world.hold.pk, Decimal("2")),
        ("out", "transfer_out", world.pharmacy.pk, Decimal("-12")),
    ]
    children = StockLayer.objects.filter(location=world.hold).order_by("origin_sequence")
    parents = [c.parent for c in children if c.parent is not None]
    assert [(c.original, c.unit_cost) for c in children] == [
        (Decimal("10"), Decimal("0.10")),
        (Decimal("2"), None),
    ]
    assert [(p.unit_cost, p.origin_date) for p in parents] == [
        (c.unit_cost, c.origin_date) for c in children
    ]
    assert ledger.on_hand(world.batch_a, world.pharmacy) == Decimal("3")
    assert ledger.on_hand(world.batch_a, world.hold) == Decimal("12")
    assert StockScope.objects.get(item=world.item, location=world.hold).last_sequence == 2
    assert ledger.verify_projections() == []


def test_a_shortfall_is_refused_and_writes_nothing(world: StockWorld) -> None:
    _receive(world, "10", None)
    with pytest.raises(ClinicError) as raised:
        _issue(world, "11")
    assert raised.value.code is ErrorCode.INSUFFICIENT_STOCK
    assert dict(raised.value.field_errors) == {"line-1": ("Not enough of this batch here.",)}
    assert StockMovement.objects.count() == 1
    assert ledger.on_hand(world.batch_a, world.pharmacy) == Decimal("10")
    with pytest.raises(ClinicError) as moved:
        _post(world, move=Move(world.batch_b, world.pharmacy, world.hold, "1"))
    assert moved.value.code is ErrorCode.INSUFFICIENT_STOCK


@pytest.mark.parametrize(
    ("line_kind", "qty", "cost", "code"),
    [
        ("receipt", "1.5", None, ErrorCode.UNIT_PRECISION),
        ("receipt", "0", None, ErrorCode.INVALID_VALUE),
        ("receipt", "3", "-0.01", ErrorCode.INVALID_VALUE),
        ("issue", "-1", "0.10", ErrorCode.INVALID_VALUE),
        ("transfer_in", "1", None, ErrorCode.INVALID_VALUE),
    ],
)
def test_invalid_lines_are_refused_before_any_write(
    world: StockWorld, line_kind: str, qty: str, cost: str | None, code: ErrorCode
) -> None:
    _receive(world, "5", None)
    with pytest.raises(ClinicError) as raised:
        _post(world, Line(world.batch_a, world.pharmacy, qty, line_kind, cost))
    assert raised.value.code is code
    assert StockMovement.objects.count() == 1


def test_a_counted_or_reviewed_scope_refuses_postings(world: StockWorld) -> None:
    receipt = _receive(world, "5", None)
    scope = StockScope.objects.get(item=world.item, location=world.pharmacy)
    StockScope.objects.filter(pk=scope.pk).update(gate_reference=uuid.uuid4())
    with pytest.raises(ClinicError) as gated:
        _issue(world, "1")
    assert gated.value.code is ErrorCode.COUNT_IN_PROGRESS
    StockScope.objects.filter(pk=scope.pk).update(
        gate_reference=None, review_required_at=receipt.posted_at
    )
    with pytest.raises(ClinicError) as reviewed:
        _issue(world, "1")
    assert reviewed.value.code is ErrorCode.INVALID_VALUE
    assert ledger.on_hand(world.batch_a, world.pharmacy) == Decimal("5")


def test_a_movement_out_of_its_scope_sequence_is_refused_by_the_database(world: StockWorld) -> None:
    document = _receive(world, "5", None)
    scope = StockScope.objects.get(item=world.item, location=world.pharmacy)
    with pytest.raises(IntegrityError, match="not the scope's next"), transaction.atomic():
        StockMovement.objects.create(
            document=document,
            line_no=9,
            effect="main",
            kind="adjustment",
            scope=scope,
            sequence=7,
            item=world.item,
            batch=world.batch_a,
            location=world.pharmacy,
            delta=Decimal("1"),
            posted_at=document.posted_at,
        )


def test_a_balance_that_disagrees_with_its_ledger_fails_the_deferred_check(
    world: StockWorld,
) -> None:
    _receive(world, "5", None)
    scope = StockScope.objects.get(item=world.item, location=world.pharmacy)
    with transaction.atomic():
        StockBalance.objects.filter(batch=world.batch_a).update(quantity=Decimal("50"))
        assert ledger.verify_projections() == [str(scope.pk)]
        with pytest.raises(IntegrityError, match="disagree"):
            force_deferred_checks()
        transaction.set_rollback(True)
    # A layer whose remainder disagrees with its allocations is refused the same way.
    with transaction.atomic():
        StockLayer.objects.update(remaining=Decimal("4"))
        with pytest.raises(IntegrityError, match="disagree"):
            force_deferred_checks()
        transaction.set_rollback(True)
    assert ledger.verify_projections() == []
