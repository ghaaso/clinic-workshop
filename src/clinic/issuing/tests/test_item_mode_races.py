"""What changes the mode in force racing an issue post, on two connections with real commits
(G05-23; D04-32; root gate PQ-01). The post reads the mode before its locks and checks it again
once it holds the item row (FOR NO KEY UPDATE, ``issues._lock_item``) and the item's scope rows
(``ledger.lock_scopes``).

- Before a first count, S05's mode change locks the item FOR UPDATE: a change that holds it
  first makes the waiting post refuse, with nothing written; a post that holds it first is
  posted under the mode it read, and the change follows. The lock-removal experiment shows the
  item lock is what decides.
- After a count, a count's save starts the next period with the mode it records and holds the
  scope rows while it does: the waiting post sees it under the scope lock and refuses.
  Verified by hand on 6 November 2026: with the re-check removed, the post captured a bill in
  the count-derived period (the test fails).

Synthetic throughout.
"""

from __future__ import annotations

from typing import Any

import pytest

from clinic.catalogue.models import Item
from clinic.identity.testing import Clock
from clinic.inventory import ledger
from clinic.issuing import issues
from clinic.issuing.models import IssueDraft
from clinic.issuing.testing import IssueWorld, build_issue_world
from clinic.operations.models import PostedDocument
from clinic.operations.testing import hold_then_race
from clinic.reconciliation import modes
from clinic.reconciliation.testing import CountWorld, build_count_world, day
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.serial


@pytest.fixture
def world(committed_db: None, frozen_clock: Clock) -> IssueWorld:
    """A full-capture clinic default with stock to issue; the medicine has no mode of its own."""
    w = build_issue_world(frozen_clock.now())
    issues.set_default_mode(w.stock.ctx().authority, "full_capture", expected_version=1)
    w.receive(w.batch_a, "5")
    return w


def _switch(w: IssueWorld, mode: str) -> Any:
    def call() -> Item:
        return modes.set_item_mode(
            w.stock.ctx().authority, w.item.pk, mode=mode, level=None, expected_mode="",
            expected_level=None,
        )  # fmt: skip

    return call


def _post(w: IssueWorld, draft: IssueDraft) -> Any:
    return lambda: w.post(draft, book="SYN-BOOK-A", number="0701")


def _issues_posted() -> int:
    return PostedDocument.objects.filter(doc_type="issue", purpose="post").count()


def _unlocked_item(draft: IssueDraft) -> Item:
    """``issues._lock_item`` without its row lock: the same version and active checks."""
    item = Item.objects.get(pk=draft.item_id)
    if item.version != draft.item_version or not item.is_active:
        raise ClinicError(ErrorCode.VERSION_CONFLICT, "The medicine's details changed.")
    return item


def test_a_mode_change_holding_the_item_makes_the_waiting_post_refuse(world: IssueWorld) -> None:
    w = world
    draft = w.draft("1")
    race = hold_then_race(_switch(w, "count_derived"), _post(w, draft))
    assert race.first.error is None
    assert race.second_was_blocked, "the post waits on the item row the change holds"
    error = race.second.error
    assert isinstance(error, ClinicError) and error.code is ErrorCode.VERSION_CONFLICT
    assert "bill mode changed" in error.message
    draft.refresh_from_db()
    assert (draft.status, _issues_posted()) == ("draft", 0)
    assert ledger.on_hand(w.batch_a, w.pharmacy) == 5
    assert ledger.verify_projections() == []
    # Posted again under the new mode, the bill is refused and a pending reason posts.
    outcome = w.post(draft)
    assert IssueDraft.objects.get(posted_document_id=outcome.document_id).posted_mode == (
        "count_derived"
    )


def test_a_post_holding_the_item_posts_under_its_mode_and_the_change_follows(
    world: IssueWorld,
) -> None:
    w = world
    draft = w.draft("1")
    race = hold_then_race(_post(w, draft), _switch(w, "count_derived"))
    assert race.first.error is None and race.second.error is None
    assert race.second_was_blocked, "the change waits on the item row the post holds"
    draft.refresh_from_db()
    assert (draft.status, draft.posted_mode) == ("posted", "full_capture")
    w.item.refresh_from_db()
    assert w.item.reconciliation_mode == "count_derived"
    assert ledger.on_hand(w.batch_a, w.pharmacy) == 4


def test_experiment_without_the_item_lock_the_post_uses_the_mode_it_read_before(
    world: IssueWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With ``_lock_item`` replaced by an unlocked read, the post reads the item while the
    change is uncommitted, so its check under the 'lock' sees the old mode, and it captures the
    bill under full capture although the change to count-derived committed first or alongside.
    The item lock is what refuses it in the first test. This relies on the foreign key from
    the bill line to the item being checked at commit (Django's DEFERRABLE INITIALLY
    DEFERRED), not at the insert: checked at once, its FOR KEY SHARE would wait for the
    change's FOR UPDATE and the post would then read the new mode for another reason."""
    monkeypatch.setattr(issues, "_lock_item", _unlocked_item)
    w = world
    draft = w.draft("1")
    race = hold_then_race(_switch(w, "count_derived"), _post(w, draft))
    assert race.first.error is None
    assert race.second.error is None, race.second.error
    draft.refresh_from_db()
    assert (draft.status, draft.posted_mode) == ("posted", "full_capture")
    w.item.refresh_from_db()
    assert w.item.reconciliation_mode == "count_derived"


# --- a count's save starts the next period (root gate PQ-01) -----------------------------------


@pytest.fixture
def counted(committed_db: None, frozen_clock: Clock) -> CountWorld:
    """Counted once while full capture (the period is full capture), then set back to the
    clinic default (count-derived), which the next count records."""
    frozen_clock.current = day(9, 1)
    w = build_count_world(frozen_clock.now())
    frozen_clock.current = day(10, 1)
    w.receive(w.batch_a, "20")
    frozen_clock.advance(minutes=5)
    authority = w.issue.stock.ctx().authority
    modes.set_item_mode(authority, w.item.pk, mode="full_capture", level=None, expected_mode="",
                        expected_level=None)  # fmt: skip
    w.count({w.batch_a: "20"})
    modes.set_item_mode(authority, w.item.pk, mode="", level=None, expected_mode="full_capture",
                        expected_level=None)  # fmt: skip
    frozen_clock.advance(hours=1)
    return w


def test_a_count_saved_while_the_post_waits_makes_it_refuse(counted: CountWorld) -> None:
    """Lock: the item's ``StockScope`` rows. The count's save holds them while it records the
    next period's mode (count-derived); the post read full capture before its locks, waits at
    ``ledger.lock_scopes``, then sees the saved count under the lock and refuses: no bill is
    captured in a count-derived period."""
    w = counted
    draft = w.issue.draft("1")
    count = w.start()
    w.observe(count, w.batch_a, "20")
    race = hold_then_race(
        lambda: w.save(count), lambda: w.issue.post(draft, book="SYN-BOOK-A", number="0711")
    )
    assert race.first.error is None
    assert race.second_was_blocked, "the post waits on the scope rows the save holds"
    error = race.second.error
    assert isinstance(error, ClinicError) and error.code is ErrorCode.VERSION_CONFLICT
    draft.refresh_from_db()
    assert draft.status == "draft"
    assert _issues_posted() == 0
    count.refresh_from_db()
    assert count.mode == "count_derived"
    assert issues.posting_mode(w.item) == "count_derived"
    assert ledger.verify_projections() == []
