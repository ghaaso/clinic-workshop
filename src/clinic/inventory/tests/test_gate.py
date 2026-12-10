"""The count gate: the ledger's ``set_gate`` and ``release_gate`` and the database backstop
(kernel follow-up, G05-24, S05 proposals 11 and 13)."""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

import pytest
from django.db import IntegrityError, transaction

from clinic.inventory import ledger
from clinic.inventory.models import StockMovement, StockScope
from clinic.operations.kernel import Posting, run_command
from clinic.operations.models import PostedDocument
from clinic.operations.testing import SYN_STOCK, Line, StockWorld, post_reference
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db


def _receive(world: StockWorld, qty: str) -> PostedDocument:
    outcome = post_reference(
        world.ctx(), uuid.uuid4(), lines=[Line(world.batch_a, world.pharmacy, qty, "receipt")]
    )
    return PostedDocument.objects.get(pk=outcome.document_id)


def _scope(world: StockWorld) -> StockScope:
    return StockScope.objects.get(item=world.item, location=world.pharmacy)


def test_set_gate_gates_and_release_gate_releases_only_its_own_reference(
    world: StockWorld,
) -> None:
    _receive(world, "5")
    count = uuid.uuid4()
    with transaction.atomic():
        scopes = ledger.lock_scopes([(world.item.pk, world.pharmacy.pk)])
        ledger.set_gate(scopes.values(), count, at=world.ctx().at)
    scope = _scope(world)
    assert (scope.gate_reference, scope.gated_at) == (count, world.ctx().at)
    # A gated scope is refused by the ledger before anything is written.
    with pytest.raises(ClinicError) as gated:
        post_reference(
            world.ctx(), uuid.uuid4(), lines=[Line(world.batch_a, world.pharmacy, "-1", "issue")]
        )
    assert gated.value.code is ErrorCode.COUNT_IN_PROGRESS
    # Gating twice, or releasing another reference's gate, is a programming error.
    with pytest.raises(RuntimeError, match="already gated"), transaction.atomic():
        ledger.set_gate([scope], uuid.uuid4(), at=world.ctx().at)
    with pytest.raises(RuntimeError, match="not gated by"), transaction.atomic():
        ledger.release_gate([scope], uuid.uuid4())
    assert _scope(world).gate_reference == count
    with transaction.atomic():
        ledger.release_gate([scope], count)
    released = _scope(world)
    assert (released.gate_reference, released.gated_at) == (None, None)
    post_reference(
        world.ctx(), uuid.uuid4(), lines=[Line(world.batch_a, world.pharmacy, "-1", "issue")]
    )
    assert ledger.on_hand(world.batch_a, world.pharmacy) == Decimal("4")


def _raw_movement(world: StockWorld, scope: StockScope) -> None:
    """A command that opens its document and writes a movement with the ORM, around
    ``lock_scopes`` (no layer, so the deferred check refuses it if nothing earlier does)."""

    def body(posting: Posting) -> dict[str, Any]:
        document = posting.open_document(
            SYN_STOCK, source_kind=SYN_STOCK.code, source_id=uuid.uuid4(), reason="SYN raw"
        )
        locked = StockScope.objects.select_for_update().get(pk=scope.pk)
        StockScope.objects.filter(pk=scope.pk).update(last_sequence=locked.last_sequence + 1)
        StockMovement.objects.create(
            document=document,
            line_no=1,
            effect="main",
            kind="adjustment",
            scope=scope,
            sequence=locked.last_sequence + 1,
            item=world.item,
            batch=world.batch_a,
            location=world.pharmacy,
            delta=Decimal("1"),
            posted_at=document.posted_at,
        )
        return {}

    run_command(
        world.ctx(),
        operation="syn.raw_movement",
        key=uuid.uuid4(),
        payload={},
        capabilities=("receipt.post",),
        classification="stock",
        body=body,
    )


def test_the_database_refuses_a_movement_into_a_gated_scope(world: StockWorld) -> None:
    """A writer that goes around ``lock_scopes`` cannot post into a count in progress:
    ``clinic_movement_sequence`` refuses the insert (inventory 0007)."""
    _receive(world, "5")
    scope = _scope(world)
    gate = {"gate_reference": uuid.uuid4(), "gated_at": world.ctx().at}
    StockScope.objects.filter(pk=scope.pk).update(**gate)
    with pytest.raises(IntegrityError, match="gated by count"):
        _raw_movement(world, scope)
    # Without the gate the same write passes the insert and is refused only at the deferred
    # check (it has no layer), so the refusal above is the gate's.
    StockScope.objects.filter(pk=scope.pk).update(gate_reference=None, gated_at=None)
    with pytest.raises(IntegrityError, match="does not match its layer"):
        _raw_movement(world, scope)
    assert StockMovement.objects.filter(scope=scope).count() == 1
