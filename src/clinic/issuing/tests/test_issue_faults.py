"""Fault injection with real commits (S04; T13): a failure at any checkpoint of the issue post or
the bill-book entry rolls the whole command back (no document, movement, layer change, bill,
link, operation record or audit row, and the draft is still a draft), and the same key then
posts once. A checkpoint that a command never reaches would make its test fail, so the lists
below are exactly the checkpoints each command passes.
"""

from __future__ import annotations

import pytest

from clinic.identity.testing import Clock
from clinic.inventory import ledger
from clinic.inventory.models import LayerAllocation, StockBalance, StockLayer, StockMovement
from clinic.issuing import issues, references
from clinic.issuing.models import BillLine, BillReference, IssueBillLink, IssueDraft
from clinic.issuing.testing import IssueWorld, build_issue_world
from clinic.operations import faults
from clinic.operations.faults import InjectedFault
from clinic.operations.models import AuditEvent, OperationRecord, PostedDocument

ISSUE_POINTS = (
    "after_document",
    "after_movements",
    "after_references",
    "after_audit",
    "after_operation_record",
    "before_commit",
)
BILL_POINTS = (
    "after_document",
    "after_references",
    "after_audit",
    "after_operation_record",
    "before_commit",
)


@pytest.fixture
def world(committed_db: None, frozen_clock: Clock) -> IssueWorld:
    w = build_issue_world(frozen_clock.now())
    issues.set_default_mode(w.stock.ctx().authority, "full_capture", expected_version=1)
    w.receive(w.batch_a, "5")
    return w


def _state() -> tuple[object, ...]:
    return (
        PostedDocument.objects.count(),
        StockMovement.objects.count(),
        LayerAllocation.objects.count(),
        tuple(StockLayer.objects.order_by("pk").values_list("remaining", flat=True)),
        tuple(StockBalance.objects.order_by("pk").values_list("quantity", flat=True)),
        BillReference.objects.count(),
        BillLine.objects.count(),
        IssueBillLink.objects.count(),
        OperationRecord.objects.count(),
        AuditEvent.objects.count(),
    )


@pytest.mark.parametrize("point", ISSUE_POINTS)
def test_an_issue_fault_rolls_everything_back_and_the_key_then_posts_once(
    world: IssueWorld, point: str
) -> None:
    w = world
    draft = w.draft("3")
    before = _state()
    with faults.inject(faults.fail_at(point)), pytest.raises(InjectedFault):
        w.post(draft, book="SYN-BOOK-A", number="0001")
    assert _state() == before, point
    draft.refresh_from_db()
    assert (draft.status, draft.version, draft.bill_number) == ("draft", 1, ""), point
    outcome = w.post(draft, book="SYN-BOOK-A", number="0001")
    assert not outcome.replayed
    again = w.post(draft, book="SYN-BOOK-A", number="0001")
    assert again.replayed and again.document_id == outcome.document_id
    assert ledger.on_hand(w.batch_a, w.pharmacy) == 2
    assert IssueBillLink.objects.count() == 1
    assert ledger.verify_projections() == []


@pytest.mark.parametrize("point", BILL_POINTS)
def test_a_bill_entry_fault_rolls_everything_back_and_the_key_then_records_once(
    world: IssueWorld, point: str
) -> None:
    w = world
    pending = w.issue("2", pending="bill_later")
    issue = IssueDraft.objects.get(posted_document_id=pending.document_id)
    entry = w.bill_entry(book="SYN-BOOK-B", number="0002", for_issue=issue)
    before = _state()
    with faults.inject(faults.fail_at(point)), pytest.raises(InjectedFault):
        w.record(entry)
    assert _state() == before, point
    entry.refresh_from_db()
    assert entry.status == "draft", point
    seen = entry.version
    outcome = w.record(entry)
    # The same request again (the version the clerk saw) replays the first outcome.
    replay = references.record(w.ctx(), key=entry.post_key, draft_id=entry.pk, version=seen)
    assert replay.replayed and replay.document_id == outcome.document_id
    assert IssueBillLink.objects.filter(issue=issue).count() == 1
    assert ledger.on_hand(w.batch_a, w.pharmacy) == 3, "a bill entry moves no stock"


@pytest.mark.parametrize("point", ISSUE_POINTS)
def test_a_fault_while_linking_to_a_recorded_bill_rolls_back_and_the_key_then_posts_once(
    world: IssueWorld, point: str
) -> None:
    """The capture's other path (S04 gate, G04-15): the bill is already recorded from the
    book, and the issue links to its line instead of creating a bill."""
    w = world
    w.record(w.bill_entry(book="SYN-BOOK-C", number="0003", lines=[(w.item, "5")]))
    draft = w.draft("3")
    before = _state()
    with faults.inject(faults.fail_at(point)), pytest.raises(InjectedFault):
        w.post(draft, book="SYN-BOOK-C", number="0003")
    assert _state() == before, point
    outcome = w.post(draft, book="SYN-BOOK-C", number="0003")
    again = w.post(draft, book="SYN-BOOK-C", number="0003")
    assert again.replayed and again.document_id == outcome.document_id
    assert BillReference.objects.count() == 1 and IssueBillLink.objects.count() == 1
    assert ledger.verify_projections() == []


@pytest.mark.parametrize("point", BILL_POINTS)
def test_a_fault_while_recording_count_derived_period_lines_rolls_back(
    world: IssueWorld, point: str
) -> None:
    """A count-derived entry: a period line linked to no issue (G04-15)."""
    w = world
    issues.set_default_mode(w.stock.ctx().authority, "count_derived", expected_version=2)
    entry = w.bill_entry(book="SYN-BOOK-D", number="0004", lines=[(w.item, "2")])
    entry.refresh_from_db()
    before = _state()
    with faults.inject(faults.fail_at(point)), pytest.raises(InjectedFault):
        w.record(entry)
    assert _state() == before, point
    entry.refresh_from_db()
    assert entry.status == "draft", point
    outcome = w.record(entry)
    assert not outcome.replayed
    assert references.unlinked_period_lines().count() == 1
    assert not IssueBillLink.objects.exists()
