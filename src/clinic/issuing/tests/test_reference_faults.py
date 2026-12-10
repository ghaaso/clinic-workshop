"""Fault injection with real commits for the last bill-reference path (S04 gate, G04-20): an
issue that adds a new line to a bill an earlier issue captured at the counter. A failure at any
checkpoint rolls the whole command back (including the added line and its dependency), and the
same key then posts once. The other four reference paths are in ``test_issue_faults.py``.
"""

from __future__ import annotations

from datetime import date

import pytest

from clinic.catalogue import services as catalogue
from clinic.identity.testing import Clock
from clinic.inventory import ledger
from clinic.inventory import services as inventory
from clinic.inventory.models import LayerAllocation, StockBalance, StockLayer, StockMovement
from clinic.issuing import issues
from clinic.issuing.models import BillLine, BillReference, IssueBillLink
from clinic.issuing.testing import IssueWorld, build_issue_world
from clinic.operations import faults
from clinic.operations.faults import InjectedFault
from clinic.operations.models import AuditEvent, OperationRecord, PostedDocument
from clinic.operations.testing import random_tag

ISSUE_POINTS = (
    "after_document",
    "after_movements",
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
def test_a_fault_while_adding_a_line_to_a_captured_bill_rolls_back_and_the_key_posts_once(
    world: IssueWorld, point: str
) -> None:
    w = world
    authority = w.stock.ctx().authority
    other = catalogue.create_item(
        authority,
        sku=f"SYN-{random_tag(8)}",
        display_name=f"SYN Ibuprofen {random_tag(6)}",
        strength_text="200 mg",
        dosage_form="tablet",
        base_unit="tablet",
        quantum="1",
        pack_label="strip",
        units_per_pack="10",
        effective_from=date(2026, 1, 1),
    )
    other_batch = inventory.register_batch(
        authority, other, lot="SYN-I1", expiry_date=date(2027, 9, 30), expiry_precision="day"
    )
    w.receive(other_batch, "20")
    # The first issue captures the bill with a line for the first medicine.
    w.post(w.draft("1"), book="SYN-BOOK-E", number="0005")
    assert BillLine.objects.count() == 1
    # The second medicine is not on the bill yet: posting adds a line to it.
    second = issues.start(w.ctx().authority, item=other, conversion=None, quantity="4")
    before = _state()
    with faults.inject(faults.fail_at(point)), pytest.raises(InjectedFault):
        w.post(second, book="SYN-BOOK-E", number="0005")
    assert _state() == before, point
    second.refresh_from_db()
    assert (second.status, second.version) == ("draft", 1), point
    outcome = w.post(second, book="SYN-BOOK-E", number="0005")
    assert not outcome.replayed
    again = w.post(second, book="SYN-BOOK-E", number="0005")
    assert again.replayed and again.document_id == outcome.document_id
    assert BillReference.objects.count() == 1
    assert BillLine.objects.count() == 2 and IssueBillLink.objects.count() == 2
    assert ledger.on_hand(other_batch, w.pharmacy) == 16
    assert ledger.verify_projections() == []
