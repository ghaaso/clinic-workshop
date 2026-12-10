"""Controlled reversal with dependencies (T05, T10, T18 as far as S02 reaches).

A reversal is a new document that undoes the original's effects exactly; it is refused while a
later document still relies on the original. Quantities are written out by hand.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

import pytest

from clinic.finance import ledger as finance
from clinic.finance.ledger import Entry
from clinic.finance.models import Allocation, Journal, JournalLine
from clinic.identity import services as identity
from clinic.identity.permissions import Authority
from clinic.inventory import ledger as stock
from clinic.inventory.models import LayerAllocation, StockLayer, StockMovement
from clinic.operations.models import AuditEvent, OperationRecord, PostedDocument
from clinic.operations.reversal import reverse_document
from clinic.operations.testing import (
    SYN_MONEY,
    SYN_PAY,
    Apply,
    Created,
    Line,
    Move,
    Owe,
    Pay,
    StockWorld,
    context_for,
    lcu,
    post_reference,
)
from clinic.operations.visibility import describe
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db


def _post(
    world: StockWorld, *lines: Line, move: Move | None = None, **kwargs: Any
) -> PostedDocument:
    outcome = post_reference(world.ctx(), uuid.uuid4(), lines=list(lines), move=move, **kwargs)
    return PostedDocument.objects.get(pk=outcome.document_id)


def _reverse(
    world: StockWorld, document: PostedDocument, key: uuid.UUID | None = None
) -> PostedDocument:
    outcome = reverse_document(
        world.ctx(), key=key or uuid.uuid4(), document_id=document.pk, reason="SYN entered twice"
    )
    return PostedDocument.objects.get(pk=outcome.document_id)


def _refused(world: StockWorld, document: PostedDocument) -> ErrorCode:
    with pytest.raises(ClinicError) as raised:
        _reverse(world, document)
    return raised.value.code


def test_reversing_a_receipt_removes_its_stock_and_links_both_documents(world: StockWorld) -> None:
    receipt = _post(world, Line(world.batch_a, world.pharmacy, "10", "receipt", "0.10"))
    reversal = _reverse(world, receipt)
    assert reversal.number == "REV-000001"
    assert (reversal.purpose, reversal.classification, reversal.reason) == (
        "reverse",
        "stock",
        "SYN entered twice",
    )
    receipt.refresh_from_db()
    assert (receipt.status, reversal.reversal_of_id) == ("reversed", receipt.pk)
    opposite = StockMovement.objects.get(document=reversal)
    assert (opposite.kind, opposite.delta, opposite.sequence) == ("reversal", Decimal("-10"), 2)
    assert StockLayer.objects.get().remaining == Decimal("0")
    assert stock.on_hand(world.batch_a, world.pharmacy) == Decimal("0")
    assert stock.verify_projections() == []
    assert AuditEvent.objects.get(document=reversal).action == "operations.document.reverse"


def test_reversing_an_issue_gives_the_quantity_back_to_the_layers_it_came_from(
    world: StockWorld,
) -> None:
    _post(world, Line(world.batch_a, world.pharmacy, "10", "receipt", "0.10"))
    _post(world, Line(world.batch_a, world.pharmacy, "5", "receipt", "0.20"))
    issue = _post(world, Line(world.batch_a, world.pharmacy, "-12", "issue"))
    _reverse(world, issue)
    assert list(
        StockLayer.objects.order_by("origin_sequence").values_list("remaining", flat=True)
    ) == [
        Decimal("10"),
        Decimal("5"),
    ]
    returned = LayerAllocation.objects.filter(reversal_of__isnull=False).order_by("quantity")
    assert [a.quantity for a in returned] == [Decimal("-10"), Decimal("-2")]
    assert stock.on_hand(world.batch_a, world.pharmacy) == Decimal("15")
    assert stock.verify_projections() == []


def test_a_receipt_used_by_a_later_issue_is_reversed_only_after_that_issue(
    world: StockWorld,
) -> None:
    receipt = _post(world, Line(world.batch_a, world.pharmacy, "10"))
    issue = _post(world, Line(world.batch_a, world.pharmacy, "-1", "issue"))
    assert _refused(world, receipt) is ErrorCode.DEPENDENT_POSTINGS
    _reverse(world, issue)
    _reverse(world, receipt)
    assert stock.on_hand(world.batch_a, world.pharmacy) == Decimal("0")


def test_a_document_that_used_its_own_receipt_can_be_reversed(world: StockWorld) -> None:
    """Root gate G02-13: no later posting relies on it, so nothing blocks."""
    both = _post(
        world,
        Line(world.batch_a, world.pharmacy, "10", "receipt", "0.10"),
        Line(world.batch_a, world.pharmacy, "-4", "issue"),
    )
    _reverse(world, both)
    assert stock.on_hand(world.batch_a, world.pharmacy) == Decimal("0")
    assert StockLayer.objects.get().remaining == Decimal("0")
    assert stock.verify_projections() == []


def test_a_restricted_reversal_keeps_no_result_in_the_key_record(world: StockWorld) -> None:
    """Root gate G02-11."""
    pay = _post(world, Line(world.batch_a, world.pharmacy, "1"), doc_type=SYN_PAY)
    approver, _ = identity.console_bootstrap(
        "syn-approver",
        "SYN Approver",
        ["payroll.approve", "payroll.read", "audit.read"],
        reason="synthetic",
        at=world.ctx().at,
    )
    key = uuid.uuid4()
    reverse_document(context_for(approver), key=key, document_id=pay.pk, reason="SYN twice")
    record = OperationRecord.objects.get(pk=key)
    assert (record.restricted, record.result) == (True, {})
    reversal = PostedDocument.objects.get(reversal_of=pay)
    assert (reversal.classification, reversal.number) == ("restricted", "RVR-000001")


def test_a_transfer_is_reversed_back_into_its_source_layers(world: StockWorld) -> None:
    _post(world, Line(world.batch_a, world.pharmacy, "10", "receipt", "0.10"))
    moved = _post(world, move=Move(world.batch_a, world.pharmacy, world.hold, "4"))
    _reverse(world, moved)
    assert stock.on_hand(world.batch_a, world.pharmacy) == Decimal("10")
    assert stock.on_hand(world.batch_a, world.hold) == Decimal("0")
    assert stock.verify_projections() == []


def test_stock_moved_on_by_a_transfer_blocks_the_transfers_reversal(world: StockWorld) -> None:
    _post(world, Line(world.batch_a, world.pharmacy, "10"))
    moved = _post(world, move=Move(world.batch_a, world.pharmacy, world.hold, "4"))
    _post(world, Line(world.batch_a, world.hold, "-1", "issue"))
    assert _refused(world, moved) is ErrorCode.DEPENDENT_POSTINGS
    assert stock.on_hand(world.batch_a, world.hold) == Decimal("3")


def test_a_document_is_reversed_once_and_a_reversal_is_never_reversed(world: StockWorld) -> None:
    receipt = _post(world, Line(world.batch_a, world.pharmacy, "10"))
    key = uuid.uuid4()
    reversal = _reverse(world, receipt, key)
    assert _reverse(world, receipt, key).pk == reversal.pk  # the same key replays
    assert _refused(world, receipt) is ErrorCode.VERSION_CONFLICT
    assert _refused(world, reversal) is ErrorCode.INVALID_VALUE
    assert StockMovement.objects.count() == 2


def test_reversal_needs_the_types_capability_and_a_reason(
    world: StockWorld, frozen_clock: object
) -> None:
    receipt = _post(world, Line(world.batch_a, world.pharmacy, "10"))
    clerk, _ = identity.console_bootstrap(
        "syn-clerk", "SYN Clerk", ["audit.read"], reason="synthetic", at=world.ctx().at
    )
    with pytest.raises(ClinicError) as forbidden:
        reverse_document(context_for(clerk), key=uuid.uuid4(), document_id=receipt.pk, reason="x")
    assert forbidden.value.code is ErrorCode.FORBIDDEN
    assert AuditEvent.objects.get(outcome="denied").change == {"needs": ["stock.reverse"]}
    with pytest.raises(ClinicError) as reasonless:
        reverse_document(world.ctx(), key=uuid.uuid4(), document_id=receipt.pk, reason="  ")
    assert reasonless.value.code is ErrorCode.INVALID_VALUE
    with pytest.raises(ClinicError) as missing:
        reverse_document(world.ctx(), key=uuid.uuid4(), document_id=uuid.uuid4(), reason="x")
    assert missing.value.code is ErrorCode.FORBIDDEN


def test_a_document_the_caller_may_not_see_answers_like_a_missing_one(world: StockWorld) -> None:
    hidden = _post(world, Line(world.batch_a, world.pharmacy, "1"), doc_type=SYN_PAY)
    stock_doc = _post(world, Line(world.batch_a, world.pharmacy, "1"))
    reverser, _ = identity.console_bootstrap(
        "syn-reverser", "SYN Reverser", ["stock.reverse"], reason="synthetic", at=world.ctx().at
    )
    answers = []
    for user, document_id in [
        (world.poster, hidden.pk),
        (world.poster, uuid.uuid4()),
        (reverser, stock_doc.pk),
    ]:
        with pytest.raises(ClinicError) as refused:
            reverse_document(
                context_for(user), key=uuid.uuid4(), document_id=document_id, reason="x"
            )
        answers.append((refused.value.code, str(refused.value)))
    assert len(set(answers)) == 1 and answers[0][0] is ErrorCode.FORBIDDEN
    assert not PostedDocument.objects.filter(purpose="reverse").exists()


def test_blocking_postings_are_named_only_as_far_as_the_caller_may_see(world: StockWorld) -> None:
    seen = _post(world, Line(world.batch_a, world.pharmacy, "1"))
    unseen = _post(world, Line(world.batch_a, world.pharmacy, "1"), doc_type=SYN_PAY)
    viewer = Authority(world.poster, mfa_verified=True, at=world.ctx().at)
    assert describe(viewer, [seen, unseen]) == f"{seen.number}, 1 later posting you cannot view"
    assert describe(viewer, [unseen, unseen]) == "2 later postings you cannot view"


def test_money_documents_are_reversed_after_the_allocations_that_rely_on_them(
    world: StockWorld,
) -> None:
    supplier = uuid.uuid4()
    invoice = Created()
    first = post_reference(
        world.ctx(),
        uuid.uuid4(),
        doc_type=SYN_MONEY,
        capability="invoice.post",
        entries=[Entry(world.purchases, debit=lcu(900)), Entry(world.payable, credit=lcu(900))],
        owe=[Owe(supplier, lcu(900))],
        pay=[Pay(supplier, lcu(400))],
        created=invoice,
    )
    applied = post_reference(
        world.ctx(),
        uuid.uuid4(),
        doc_type=SYN_MONEY,
        capability="invoice.post",
        apply=[Apply(invoice.settlements[0], [(invoice.obligations[0], lcu(400))])],
    )
    original = PostedDocument.objects.get(pk=first.document_id)
    allocating = PostedDocument.objects.get(pk=applied.document_id)
    assert _refused(world, original) is ErrorCode.DEPENDENT_POSTINGS
    _reverse(world, allocating)
    assert finance.allocated_to(invoice.obligations[0]) == 0
    assert Allocation.objects.get(reversal_of__isnull=False).amount_minor == -400
    reversal = _reverse(world, original)
    mirror = Journal.objects.get(document=reversal)
    assert list(
        JournalLine.objects.filter(journal=mirror)
        .order_by("line_no")
        .values_list("account_id", "debit_minor", "credit_minor")
    ) == [(world.purchases.pk, 0, 900), (world.payable.pk, 900, 0)]
    with pytest.raises(ClinicError, match="reversed"):
        post_reference(
            world.ctx(),
            uuid.uuid4(),
            doc_type=SYN_MONEY,
            capability="invoice.post",
            apply=[Apply(invoice.settlements[0], [(invoice.obligations[0], lcu(1))])],
        )
