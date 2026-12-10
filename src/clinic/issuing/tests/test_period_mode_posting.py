"""Issues post under the mode in force for the medicine's current period (root gate PQ-01) and
count-derived pending issues before the medicine's first count take a bill (PQ-02); D04-32.

PQ-01: S05's rule (D05-16, the item-mode page) is that a mode change takes effect at the
medicine's next count, so each period keeps one mode. Issue posting follows the mode recorded on
the latest bounding count (the period it opens); before the first count, the configured mode.

PQ-02: a count-derived issue posted pending leaves S04's queue when the period holding its
movement is confirmed (``periods.released_issue_ids``). A movement before the medicine's first
count lies in no period, so such an issue takes its bill like a full-capture one; one inside a
period is still left to that period. Synthetic throughout; nothing here implies who billed or
paid.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable

import pytest

from clinic.identity.testing import Clock
from clinic.inventory import ledger
from clinic.issuing import issues, pending, references
from clinic.issuing.models import BillReference, IssueBillLink, IssueDraft
from clinic.issuing.tests.test_issue_faults import BILL_POINTS, ISSUE_POINTS, _state
from clinic.issuing.tests.test_issue_screens import signed_in
from clinic.operations import faults
from clinic.operations.faults import InjectedFault
from clinic.operations.kernel import Outcome
from clinic.reconciliation import modes
from clinic.reconciliation.testing import CountWorld, build_count_world, day, local
from clinic.shared.errors import ClinicError, ErrorCode


def code_of(call: Callable[[], object]) -> ErrorCode:
    with pytest.raises(ClinicError) as raised:
        call()
    return raised.value.code


def set_item_mode(w: CountWorld, mode: str) -> None:
    w.item.refresh_from_db()
    modes.set_item_mode(
        w.issue.stock.ctx().authority, w.item.pk, mode=mode, level=None,
        expected_mode=w.item.reconciliation_mode, expected_level=None,
    )  # fmt: skip
    w.item.refresh_from_db()


def issue_row(outcome: Outcome) -> IssueDraft:
    return IssueDraft.objects.get(posted_document_id=outcome.document_id)


@pytest.fixture
def world(frozen_clock: Clock) -> CountWorld:
    """Built on 1 September 2026 (every grant effective); the clinic default count-derived."""
    frozen_clock.current = day(9, 1)
    w = build_count_world(frozen_clock.now())
    frozen_clock.current = day(10, 1)
    w.receive(w.batch_a, "20")
    frozen_clock.advance(minutes=5)
    return w


# --- PQ-01: the period's mode, until the next count --------------------------------------------


@pytest.mark.django_db
def test_a_mode_change_after_a_count_takes_effect_at_the_next_count(
    world: CountWorld, frozen_clock: Clock, password: str
) -> None:
    w = world
    set_item_mode(w, "full_capture")
    first = w.count({w.batch_a: "20"})
    assert first.mode == "full_capture"
    # Back to the clinic default (count-derived) on the item-mode page: the period that count
    # opened stays full capture, and so do its issues.
    set_item_mode(w, "")
    assert issues.item_mode(w.item) == "count_derived"
    assert issues.posting_mode(w.item) == "full_capture"
    frozen_clock.advance(hours=1)
    captured = w.issue.issue("2", book="SYN-BOOK-A", number="0901")
    assert captured.result["mode"] == "full_capture"
    assert issue_row(captured).posted_mode == "full_capture"
    client = signed_in(w.issue.counter, password, frozen_clock)
    draft = w.issue.draft("1")
    html = client.get(f"/issue/{draft.pk}/reference/").content.decode()
    assert "Bill mode (current period of this medicine)" in html
    # The next count records the changed mode and starts a count-derived period.
    frozen_clock.advance(hours=1)
    w.abandon_refused_issues()
    second = w.count({w.batch_a: "18"})
    assert second.mode == "count_derived"
    assert issues.posting_mode(w.item) == "count_derived"
    frozen_clock.advance(hours=1)
    later = w.issue.draft("1")
    assert code_of(lambda: w.issue.post(later, book="SYN-BOOK-A", number="0902")) is (
        ErrorCode.INVALID_VALUE
    )
    assert issue_row(w.issue.post(later)).posted_mode == "count_derived"


@pytest.mark.django_db
def test_before_the_first_count_the_configured_mode_is_in_force(world: CountWorld) -> None:
    w = world
    assert issues.posting_mode(w.item) == "count_derived"
    set_item_mode(w, "full_capture")
    assert issues.posting_mode(w.item) == "full_capture"
    outcome = w.issue.issue("1", book="SYN-BOOK-A", number="0903")
    assert issue_row(outcome).posted_mode == "full_capture"


# --- PQ-02: count-derived pending issues before the first count --------------------------------


@pytest.mark.django_db
def test_sequence_a_a_count_derived_issue_before_any_count_takes_its_bill(
    world: CountWorld, frozen_clock: Clock, password: str
) -> None:
    """Full-capture clinic; the medicine count-derived, never counted; an issue posted "bill to
    be written later". Before PQ-02 the list offered no bill entry and the first count's period
    starts after it: pending for good."""
    w = world
    w.set_mode("full_capture")
    set_item_mode(w, "count_derived")
    waiting = issue_row(w.issue.issue("2"))
    assert waiting.posted_mode == "count_derived"
    assert references.before_every_period(waiting)
    client = signed_in(w.issue.counter, password, frozen_clock)
    assert f"/bills/new/?for_issue={waiting.pk}" in client.get("/issue/pending/").content.decode()
    # Still so after the first count: that count's cutoff comes after the movement.
    frozen_clock.advance(hours=1)
    w.count({w.batch_a: "18"})
    assert references.before_every_period(waiting)
    w.issue.record(
        w.issue.bill_entry(
            bill_date=local(10, 1), number="1001", lines=[(w.item, "2")], for_issue=waiting
        )
    )
    assert references.is_linked(waiting)
    assert waiting not in pending.pending_issues()
    # An issue inside the open period is left to that period: no bill for it.
    frozen_clock.advance(hours=1)
    inside = issue_row(w.issue.issue("1"))
    assert inside.posted_mode == "count_derived"
    assert not references.before_every_period(inside)
    assert code_of(
        lambda: w.issue.bill_entry(bill_date=local(10, 1), number="1002", for_issue=inside)
    ) is (ErrorCode.INVALID_VALUE)
    assert (
        f"/bills/new/?for_issue={inside.pk}" not in client.get("/issue/pending/").content.decode()
    )


@pytest.mark.django_db
def test_sequence_b_an_issue_posted_under_a_count_derived_default_takes_its_bill_after_a_switch(
    world: CountWorld,
) -> None:
    """Posted pending while the clinic default was count-derived; the default then switched to
    full capture. Before this change a bill could be entered for it (the check asked the clinic
    default); after the first version of D04-32 it was refused and nothing released it."""
    w = world
    waiting = issue_row(w.issue.issue("2"))
    assert waiting.posted_mode == "count_derived"
    w.set_mode("full_capture")
    w.issue.record(
        w.issue.bill_entry(
            bill_date=local(10, 1), number="1003", lines=[(w.item, "2")], for_issue=waiting
        )
    )
    assert references.is_linked(waiting)
    assert BillReference.objects.get(number="1003").mode == "full_capture"
    assert list(pending.pending_issues()) == []


# --- faults at every checkpoint with a replay, real commits -------------------------------------


@pytest.fixture
def committed(committed_db: None, frozen_clock: Clock) -> CountWorld:
    frozen_clock.current = day(9, 1)
    w = build_count_world(frozen_clock.now())
    frozen_clock.current = day(10, 1)
    w.receive(w.batch_a, "20")
    frozen_clock.advance(minutes=5)
    return w


@pytest.mark.parametrize("point", ISSUE_POINTS)
def test_a_fault_while_posting_under_the_periods_mode_rolls_back_and_the_key_posts_once(
    committed: CountWorld, frozen_clock: Clock, point: str
) -> None:
    w = committed
    set_item_mode(w, "full_capture")
    w.count({w.batch_a: "20"})
    set_item_mode(w, "")  # configured count-derived; the period stays full capture
    frozen_clock.advance(hours=1)
    draft = w.issue.draft("3")
    before = _state()
    with faults.inject(faults.fail_at(point)), pytest.raises(InjectedFault):
        w.issue.post(draft, book="SYN-BOOK-A", number="1101")
    assert _state() == before, point
    draft.refresh_from_db()
    assert (draft.status, draft.posted_mode) == ("draft", ""), point
    outcome = w.issue.post(draft, book="SYN-BOOK-A", number="1101")
    assert not outcome.replayed and outcome.result["mode"] == "full_capture"
    again = w.issue.post(draft, book="SYN-BOOK-A", number="1101", version=1)
    assert again.replayed and again.document_id == outcome.document_id
    assert ledger.on_hand(w.batch_a, w.pharmacy) == 17
    assert ledger.verify_projections() == []


@pytest.mark.parametrize("point", BILL_POINTS)
def test_a_fault_while_billing_a_count_derived_issue_before_any_count_rolls_back(
    committed: CountWorld, point: str
) -> None:
    w = committed
    waiting = issue_row(w.issue.issue("2"))
    assert waiting.posted_mode == "count_derived"
    entry = w.issue.bill_entry(
        bill_date=local(10, 1), number="1102", lines=[(w.item, "2")], for_issue=waiting
    )
    before = _state()
    with faults.inject(faults.fail_at(point)), pytest.raises(InjectedFault):
        w.issue.record(entry)
    assert _state() == before, point
    entry.refresh_from_db()
    assert entry.status == "draft", point
    key = uuid.uuid4()
    first = w.issue.record(entry, key=key)
    assert not first.replayed and first.result["linked_issue"]
    again = references.record(w.issue.ctx(), key=key, draft_id=entry.pk, version=entry.version)
    assert again.replayed and again.document_id == first.document_id
    assert IssueBillLink.objects.count() == 1
    assert list(pending.pending_issues()) == []
