"""Two-connection races between bill references, issues and reversals, with real commits (S04;
T19; review round 1 finding 1).

Each race names the lock it depends on and is paired with a lock-removal experiment that
replaces that one call in ``clinic.issuing.references`` (every other lock stays) and shows the
wrong outcome the lock prevents. The first call is paused inside its body
(``pause_then_race``), before the kernel forces its deferred foreign-key checks, so the second
call meets only the locks the first took explicitly; the FOR KEY SHARE those checks take on
referenced rows would otherwise hide a missing lock in one of the orders.

``second_was_blocked`` is timing evidence on this machine only. These tests do not prove that
no other interleaving exists, and they say nothing about production load.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from clinic.identity.testing import Clock
from clinic.issuing import issues, pending, references
from clinic.issuing.models import BillReference, IssueBillLink, IssueDraft
from clinic.issuing.testing import IssueWorld, build_issue_world, pause_then_race
from clinic.operations import kernel
from clinic.operations.kernel import Outcome
from clinic.operations.reversal import reverse_document
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.serial

BOOK = "SYN-BOOK-R"


@pytest.fixture
def world(committed_db: None, frozen_clock: Clock) -> IssueWorld:
    w = build_issue_world(frozen_clock.now())
    issues.set_default_mode(w.stock.ctx().authority, "full_capture", expected_version=1)
    w.receive(w.batch_a, "9")
    return w


def _code(error: BaseException | None) -> ErrorCode | None:
    return error.code if isinstance(error, ClinicError) else None


def _reverse(w: IssueWorld, outcome: Outcome) -> Any:
    return lambda: reverse_document(
        w.stock.ctx(), key=uuid.uuid4(), document_id=outcome.document_id, reason="SYN mistake"
    )


def _without_hold(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(references, "hold_documents", lambda document_ids: None)


def _orphaned(issue: IssueDraft) -> bool:
    """The wrong outcome of finding 1: a posted issue that gave a bill, whose only link is to a
    reversed bill, so it is neither linked nor in the pending queue."""
    issue.refresh_from_db()
    queued = pending.pending_issues().filter(pk=issue.pk).exists()
    return issue.pending_reason == "" and not references.is_linked(issue) and not queued


def _live_entry_for_reversed_issue() -> bool:
    return IssueBillLink.objects.filter(
        document__reversed_by__isnull=True, issue__posted_document__reversed_by__isnull=False
    ).exists()


# --- an issue capturing a recorded bill against that bill's reversal --------------------------


def _capture_race(w: IssueWorld, *, capture_first: bool) -> tuple[Any, IssueDraft]:
    entry = w.record(w.bill_entry(book=BOOK, number="20", lines=[(w.item, "5")]))
    draft = w.draft("3")

    def capture() -> Outcome:
        return w.post(draft, book=BOOK, number="20")

    if capture_first:
        race = pause_then_race(capture, _reverse(w, entry), at="after_references")
    else:
        race = pause_then_race(_reverse(w, entry), capture, at="after_document")
    draft.refresh_from_db()
    return race, draft


def test_a_bill_reversal_waits_for_an_issue_capturing_the_bill_and_is_refused(
    world: IssueWorld,
) -> None:
    """Lock: the issue's FOR SHARE on the bill's documents (``references.hold_documents``),
    which the reversal's FOR UPDATE of its original waits for; it then sees the dependency."""
    race, draft = _capture_race(world, capture_first=True)
    assert race.first.error is None
    assert _code(race.second.error) is ErrorCode.DEPENDENT_POSTINGS
    assert references.is_linked(draft)
    assert references.alive_bills().count() == 1
    assert race.second_was_blocked


def test_an_issue_capturing_a_bill_being_reversed_waits_and_records_the_number_afresh(
    world: IssueWorld,
) -> None:
    """Lock: the same FOR SHARE, which waits for the reversal's FOR UPDATE; read again after
    the wait, the bill is gone, so the issue captures its number as a new bill."""
    race, draft = _capture_race(world, capture_first=False)
    assert race.first.error is None and race.second.error is None
    assert references.is_linked(draft)
    bill = references.alive_bills().get()
    assert bill.captured_at_issue and bill.document_id == draft.posted_document_id
    assert BillReference.objects.count() == 2  # the reversed one stays in history
    assert race.second_was_blocked


@pytest.mark.parametrize("capture_first", [True, False])
def test_experiment_without_the_hold_an_issue_links_only_to_a_reversed_bill(
    world: IssueWorld, monkeypatch: pytest.MonkeyPatch, capture_first: bool
) -> None:
    """Lock removal: ``hold_documents`` made a no-op. Both commit, and the issue's only link is
    to the reversed bill: it is neither linked nor pending (finding 1)."""
    _without_hold(monkeypatch)
    race, draft = _capture_race(world, capture_first=capture_first)
    assert race.first.error is None and race.second.error is None
    assert references.alive_bills().count() == 0
    assert _orphaned(draft)


# --- an issue capturing a bill whose capturing issue is being reversed (S04 gate, G04-04) ------


def _recapture_race(w: IssueWorld, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, list[str]]:
    """ISS-1 captured bill 70 with its own line; while ISS-1 is reversed (paused once it holds
    ISS-1's document FOR UPDATE, before it takes the item's scope), issue B of the same item
    gives bill 70 too. In the old order B took the scope first and then waited for the
    document, while the reversal waited for the scope: a deadlock (reasoned from the lock
    order; the old order is not rebuilt as an experiment)."""
    seen: list[str] = []
    original = kernel._is_retryable

    def spy(error: BaseException) -> bool:
        retry = original(error)
        if retry:
            seen.append(str(getattr(error.__cause__, "sqlstate", "")))
        return retry

    monkeypatch.setattr(kernel, "_is_retryable", spy)
    first = w.issue("2", book=BOOK, number="70")
    draft = w.draft("2")
    race = pause_then_race(
        _reverse(w, first), lambda: w.post(draft, book=BOOK, number="70"), at="after_document"
    )
    return race, seen


def test_an_issue_capturing_a_bill_whose_issue_is_reversed_waits_without_a_deadlock(
    world: IssueWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lock order: the capture's FOR SHARE on the bill's document comes before the issue's item
    and scope locks, as the reversal locks its document before its scope; so the issue waits
    at the document, finds bill 70 reversed with ISS-1, and captures the number afresh."""
    race, retries = _recapture_race(world, monkeypatch)
    assert race.first.error is None and race.second.error is None
    assert retries == [], "no deadlock, no retry"
    bill = references.alive_bills().get()
    assert bill.document_id == race.second.result.document_id
    assert race.second_was_blocked


def test_experiment_without_the_hold_the_issue_judges_the_bill_before_its_reversal(
    world: IssueWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lock removal: ``hold_documents`` made a no-op. The issue reads bill 70 while its reversal
    is uncommitted, finds its line fully linked to ISS-1 and is refused, although the bill is
    gone a moment later."""
    _without_hold(monkeypatch)
    race, _ = _recapture_race(world, monkeypatch)
    assert race.first.error is None
    assert _code(race.second.error) is ErrorCode.INVALID_VALUE


# --- a bill-book entry for a pending issue against that issue's reversal ---------------------


def _entry_race(w: IssueWorld, *, record_first: bool) -> Any:
    issued = w.issue("3")
    issue = IssueDraft.objects.get(posted_document_id=issued.document_id)
    entry = w.bill_entry(book=BOOK, number="30", lines=[(w.item, "3")], for_issue=issue)

    def record() -> Outcome:
        return w.record(entry)

    if record_first:
        return pause_then_race(record, _reverse(w, issued), at="after_references")
    return pause_then_race(_reverse(w, issued), record, at="after_document")


def test_an_issue_reversal_waits_for_a_bill_entry_made_for_it_and_is_refused(
    world: IssueWorld,
) -> None:
    """Lock: the entry's FOR SHARE on the issue's posted document (``hold_documents``)."""
    race = _entry_race(world, record_first=True)
    assert race.first.error is None
    assert _code(race.second.error) is ErrorCode.DEPENDENT_POSTINGS
    assert references.alive_links().count() == 1
    assert race.second_was_blocked


def test_a_bill_entry_for_an_issue_being_reversed_waits_and_is_refused(world: IssueWorld) -> None:
    """Lock: the same FOR SHARE; read again after the wait, the issue is reversed and no longer
    waits for a bill."""
    race = _entry_race(world, record_first=False)
    assert race.first.error is None
    assert _code(race.second.error) is ErrorCode.FORBIDDEN
    assert not BillReference.objects.exists()
    assert race.second_was_blocked


@pytest.mark.parametrize("record_first", [True, False])
def test_experiment_without_the_hold_a_live_entry_links_a_reversed_issue(
    world: IssueWorld, monkeypatch: pytest.MonkeyPatch, record_first: bool
) -> None:
    """Lock removal: ``hold_documents`` made a no-op. Both commit, and a live bill entry is
    linked to a reversed issue."""
    _without_hold(monkeypatch)
    race = _entry_race(world, record_first=record_first)
    assert race.first.error is None and race.second.error is None
    assert _live_entry_for_reversed_issue()


# --- one bill number recorded twice at once (the identity advisory lock) ----------------------


def test_two_entries_of_one_bill_at_once_record_it_once(world: IssueWorld) -> None:
    """Lock: the advisory lock on (source, book, number) (``references._lock_identity``), taken
    before the duplicate check and before the ``BIL`` counter."""
    w = world
    one = w.bill_entry(book=BOOK, number="40", lines=[(w.item, "1")])
    two = w.bill_entry(book=BOOK, number="40", lines=[(w.item, "1")])
    race = pause_then_race(lambda: w.record(one), lambda: w.record(two), at="after_references")
    assert race.first.error is None
    assert _code(race.second.error) is ErrorCode.VERSION_CONFLICT
    assert references.alive_bills().count() == 1
    assert race.second_was_blocked


def test_experiment_without_the_identity_lock_one_bill_is_recorded_twice(
    world: IssueWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lock removal: ``_lock_identity`` made a no-op. The second entry checks for the bill
    before the first commits, waits only at the ``BIL`` counter, and records a duplicate."""
    w = world
    monkeypatch.setattr(references, "_lock_identity", lambda *key: None)
    one = w.bill_entry(book=BOOK, number="40", lines=[(w.item, "1")])
    two = w.bill_entry(book=BOOK, number="40", lines=[(w.item, "1")])
    race = pause_then_race(lambda: w.record(one), lambda: w.record(two), at="after_references")
    assert race.first.error is None and race.second.error is None
    assert references.alive_bills().count() == 2


def test_an_issue_capturing_a_number_being_recorded_waits_and_links_to_it(
    world: IssueWorld,
) -> None:
    """Lock: the same advisory lock, shared by capture at issue time (``ISS`` and ``BIL`` have
    different counter rows, so nothing else serializes them)."""
    w = world
    entry = w.bill_entry(book=BOOK, number="50", lines=[(w.item, "5")])
    draft = w.draft("3")
    race = pause_then_race(
        lambda: w.record(entry),
        lambda: w.post(draft, book=BOOK, number="50"),
        at="after_references",
    )
    assert race.first.error is None and race.second.error is None
    bill = references.alive_bills().get()
    assert not bill.captured_at_issue
    draft.refresh_from_db()
    assert references.is_linked(draft)
    assert race.second_was_blocked


def test_experiment_without_the_identity_lock_an_issue_captures_a_duplicate_bill(
    world: IssueWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lock removal: ``_lock_identity`` made a no-op. The issue finds no bill, captures one of
    its own, and the number is recorded twice."""
    w = world
    monkeypatch.setattr(references, "_lock_identity", lambda *key: None)
    entry = w.bill_entry(book=BOOK, number="50", lines=[(w.item, "5")])
    draft = w.draft("3")
    race = pause_then_race(
        lambda: w.record(entry),
        lambda: w.post(draft, book=BOOK, number="50"),
        at="after_references",
    )
    assert race.first.error is None and race.second.error is None
    assert references.alive_bills().count() == 2
