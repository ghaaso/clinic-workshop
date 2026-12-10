"""Typed adjustments: count corrections applied to the current balance, reviewed decreases
outside a count, maker and reviewer separation, and no money (S05; T06, SYN-01).

Quantities are written out by hand. SYN Paracetamol tablets; batch A expires before batch B.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from decimal import Decimal
from functools import partial

import pytest
from django.db import IntegrityError, ProgrammingError, transaction

from clinic.finance.models import CashReceipt, Journal, Obligation
from clinic.identity.testing import Clock
from clinic.inventory.ledger import on_hand
from clinic.inventory.models import StockMovement
from clinic.issuing.models import BillLine, BillReference
from clinic.operations.models import PostedDocument
from clinic.operations.reversal import reverse_document
from clinic.reconciliation import adjustments
from clinic.reconciliation.models import AdjustmentDraft
from clinic.reconciliation.testing import CountWorld
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db


def code_of(call: Callable[[], object]) -> ErrorCode:
    with pytest.raises(ClinicError) as raised:
        call()
    return raised.value.code


def money_rows() -> tuple[int, ...]:
    """Every table a bill, cash, payable or pay effect would write."""
    return (
        Journal.objects.count(),
        Obligation.objects.count(),
        CashReceipt.objects.count(),
        BillReference.objects.count(),
        BillLine.objects.count(),
    )


def apply(w: CountWorld, count: object, *, user: object | None = None) -> object:
    return adjustments.apply_count(
        w.ctx(user or w.reviewer),  # type: ignore[arg-type]
        key=uuid.uuid4(),
        count_id=count.pk,  # type: ignore[attr-defined]
        note="",
    )


def test_syn01_a_count_correction_applies_the_difference_to_the_current_balance(
    count_world: CountWorld, frozen_clock: Clock
) -> None:
    w = count_world
    w.receive(w.batch_a, "75")
    count = w.count({w.batch_a: "73"})  # book 75, counted 73
    frozen_clock.advance(minutes=10)
    w.issue.issue("3")  # a sale after the count
    before = money_rows()
    outcome = apply(w, count)
    # Book 75, count 73, issue 3, adjustment -2: 70, never the old observed 73.
    assert on_hand(w.batch_a, w.pharmacy) == Decimal("70")
    document = PostedDocument.objects.get(pk=outcome.document_id)  # type: ignore[attr-defined]
    assert document.number.startswith("ADJ-")
    assert document.created_by_id == w.counter.pk  # the maker is the person who counted
    assert document.posted_by_id == w.reviewer.pk
    movement = StockMovement.objects.get(document=document)
    assert (movement.kind, movement.reason, movement.delta) == (
        "adjustment",
        "count_correction",
        Decimal("-2"),
    )
    result = outcome.result  # type: ignore[attr-defined]
    assert (result["cause"], result["financial_effect"]) == ("unresolved", "none")
    # An unresolved cause creates no bill, no cash, no payable and no journal.
    assert money_rows() == before


def test_the_person_who_saved_the_count_does_not_apply_it(count_world: CountWorld) -> None:
    w = count_world
    w.receive(w.batch_a, "10")
    count = w.count({w.batch_a: "9"}, user=w.reviewer)
    # Changed expectation (kernel follow-up, G05-24): INVALID_VALUE before.
    assert code_of(lambda: apply(w, count, user=w.reviewer)) is ErrorCode.SEPARATION_REQUIRED
    # The counter holds count.capture but not stock.adjust.
    assert code_of(lambda: apply(w, count, user=w.counter)) is ErrorCode.FORBIDDEN
    apply(w, count, user=w.second_reviewer)
    assert on_hand(w.batch_a, w.pharmacy) == Decimal("9")


def test_a_count_is_applied_once(count_world: CountWorld) -> None:
    w = count_world
    w.receive(w.batch_a, "10")
    count = w.count({w.batch_a: "8"})
    apply(w, count)
    assert code_of(lambda: apply(w, count, user=w.second_reviewer)) is ErrorCode.VERSION_CONFLICT
    assert on_hand(w.batch_a, w.pharmacy) == Decimal("8")


def test_a_count_without_a_difference_posts_nothing(count_world: CountWorld) -> None:
    w = count_world
    w.receive(w.batch_a, "10")
    count = w.count({w.batch_a: "10"})
    assert code_of(lambda: apply(w, count)) is ErrorCode.INVALID_VALUE


def test_a_stale_count_is_not_applied(count_world: CountWorld, frozen_clock: Clock) -> None:
    w = count_world
    earlier = w.now
    w.receive(w.batch_a, "10")
    frozen_clock.advance(minutes=5)
    count = w.count({w.batch_a: "8"})
    w.receive(w.batch_a, "2", occurred_at=earlier)  # entered late, happened before the count
    assert code_of(lambda: apply(w, count)) is ErrorCode.COUNT_STALE
    assert on_hand(w.batch_a, w.pharmacy) == Decimal("12")


def test_found_stock_is_added_at_unknown_cost(count_world: CountWorld) -> None:
    w = count_world
    w.receive(w.batch_a, "10")
    count = w.start()
    w.observe(count, w.batch_a, "10")
    w.observe(count, w.batch_b, "3", location=w.hold)
    w.save(count)
    apply(w, count)
    assert on_hand(w.batch_b, w.hold) == Decimal("3")
    movement = StockMovement.objects.get(batch=w.batch_b, kind="adjustment")
    assert movement.reason == "count_correction"


def test_an_uncounted_line_changes_nothing(count_world: CountWorld) -> None:
    w = count_world
    w.receive(w.batch_a, "10")
    w.receive(w.batch_b, "4")
    count = w.count({w.batch_a: "7", w.batch_b: None})
    apply(w, count)
    assert (on_hand(w.batch_a, w.pharmacy), on_hand(w.batch_b, w.pharmacy)) == (
        Decimal("7"),
        Decimal("4"),
    )


def prepare(w: CountWorld, **changes: object) -> AdjustmentDraft:
    values: dict[str, object] = {
        "reason": "expiry_disposal",
        "batch": w.batch_a,
        "location": w.pharmacy,
        "quantity": "5",
        "evidence": "SYN expired on shelf check",
    }
    values.update(changes)
    return adjustments.prepare(w.ctx(w.reviewer).authority, **values)  # type: ignore[arg-type]


def test_a_non_count_adjustment_needs_a_second_person(count_world: CountWorld) -> None:
    w = count_world
    w.receive(w.batch_a, "20")
    before = money_rows()
    draft = prepare(w)
    own = lambda: adjustments.post(  # noqa: E731
        w.ctx(w.reviewer), key=uuid.uuid4(), draft_id=draft.pk, version=draft.version
    )
    # Changed expectation (kernel follow-up, G05-24): INVALID_VALUE before.
    assert code_of(own) is ErrorCode.SEPARATION_REQUIRED
    outcome = adjustments.post(
        w.ctx(w.second_reviewer), key=uuid.uuid4(), draft_id=draft.pk, version=draft.version
    )
    assert on_hand(w.batch_a, w.pharmacy) == Decimal("15")
    movement = StockMovement.objects.get(document_id=outcome.document_id)
    assert (movement.kind, movement.reason) == ("adjustment", "expiry_disposal")
    draft.refresh_from_db()
    assert (draft.status, draft.posted_document_id) == ("posted", outcome.document_id)
    assert money_rows() == before
    # Reversed with stock.reverse, the units come back.
    reverse_document(
        w.ctx(w.second_reviewer), key=uuid.uuid4(), document_id=outcome.document_id, reason="SYN"
    )
    assert on_hand(w.batch_a, w.pharmacy) == Decimal("20")


def test_a_non_count_adjustment_checks_its_reason_quantity_and_evidence(
    count_world: CountWorld,
) -> None:
    w = count_world
    w.receive(w.batch_a, "5")
    for reason in ("return", "count_correction", "count_derived_usage", ""):
        assert code_of(partial(prepare, w, reason=reason)) is ErrorCode.INVALID_VALUE
    assert code_of(lambda: prepare(w, quantity="0")) is ErrorCode.INVALID_VALUE
    assert code_of(lambda: prepare(w, quantity="6")) is ErrorCode.INSUFFICIENT_STOCK
    assert code_of(lambda: prepare(w, evidence="  ")) is ErrorCode.INVALID_VALUE
    damage = prepare(w, reason="damage_after_acceptance", quantity="2")
    assert damage.reason_code == "damage_after_acceptance"
    clerk = w.counter
    assert (
        code_of(
            lambda: adjustments.prepare(
                w.ctx(clerk).authority,
                reason="expiry_disposal",
                batch=w.batch_a,
                location=w.pharmacy,
                quantity="1",
                evidence="SYN",
            )
        )
        is ErrorCode.FORBIDDEN
    )


def test_a_draft_posts_once_at_the_version_seen(count_world: CountWorld) -> None:
    w = count_world
    w.receive(w.batch_a, "20")
    draft = prepare(w)
    adjustments.post(
        w.ctx(w.second_reviewer), key=uuid.uuid4(), draft_id=draft.pk, version=draft.version
    )
    again = lambda: adjustments.post(  # noqa: E731
        w.ctx(w.second_reviewer), key=uuid.uuid4(), draft_id=draft.pk, version=draft.version
    )
    assert code_of(again) is ErrorCode.VERSION_CONFLICT
    assert on_hand(w.batch_a, w.pharmacy) == Decimal("15")


def test_an_active_count_gate_refuses_an_adjustment(count_world: CountWorld) -> None:
    w = count_world
    w.receive(w.batch_a, "20")
    draft = prepare(w)
    w.start()
    post = lambda: adjustments.post(  # noqa: E731
        w.ctx(w.second_reviewer), key=uuid.uuid4(), draft_id=draft.pk, version=draft.version
    )
    assert code_of(post) is ErrorCode.COUNT_IN_PROGRESS


def test_a_posted_draft_never_changes(count_world: CountWorld) -> None:
    w = count_world
    w.receive(w.batch_a, "20")
    draft = prepare(w)
    adjustments.post(
        w.ctx(w.second_reviewer), key=uuid.uuid4(), draft_id=draft.pk, version=draft.version
    )
    for change in (
        lambda: AdjustmentDraft.objects.filter(pk=draft.pk).update(quantity=Decimal("1")),
        lambda: AdjustmentDraft.objects.filter(pk=draft.pk).delete(),
    ):
        with pytest.raises((IntegrityError, ProgrammingError)), transaction.atomic():
            change()
