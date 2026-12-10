"""Two-connection races on the issue path with real commits (S04; T04, T05, T13; root gate
findings G01-22, G02-18, G03-15).

Each race names the lock it depends on and is paired with a lock-removal experiment: the same
race run with that one lock taken away (by replacing the call in ``clinic.issuing.issues``
where it can be, otherwise in the ledger or the kernel for that test only, so every other lock
stays) must then go wrong in the way the lock prevents, or say plainly that it does not. The
experiments run in the suite, so a lock that stops mattering, or starts being duplicated by
another one, shows up as a failing experiment.

``second_was_blocked`` is timing evidence that the second call waited for the first one's lock
on this machine; the outcomes asserted do not depend on timing. These tests do not prove that
no other interleaving exists, and they say nothing about production load.
"""

from __future__ import annotations

import itertools
import uuid
from decimal import Decimal
from types import ModuleType
from typing import Any

import pytest
from django.db import IntegrityError

from clinic.catalogue import services as catalogue
from clinic.catalogue.models import Item, UnitConversion
from clinic.identity.testing import Clock
from clinic.inventory import ledger
from clinic.inventory.models import LayerAllocation, StockBalance, StockMovement, StockScope
from clinic.issuing import issues
from clinic.issuing.models import IssueDraft
from clinic.issuing.testing import IssueWorld, build_issue_world, make_counter, pause_then_race
from clinic.operations import drafts, kernel
from clinic.operations.kernel import key_in_flight
from clinic.operations.models import DocumentCounter, PostedDocument
from clinic.operations.reversal import reverse_document
from clinic.operations.testing import SYN_STOCK, Line, hold_then_race, post_reference
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.serial


@pytest.fixture
def world(committed_db: None, frozen_clock: Clock) -> IssueWorld:
    return build_issue_world(frozen_clock.now())


class Without:
    """A module stand-in that replaces some of its functions and passes the rest through."""

    def __init__(self, module: ModuleType, **replacements: Any) -> None:
        self._module = module
        self._replacements = replacements

    def __getattr__(self, name: str) -> Any:
        if name in self._replacements:
            return self._replacements[name]
        return getattr(self._module, name)


def _unlocked_item(draft: IssueDraft) -> Item:
    """``issues._lock_item`` without its row lock: the same version and active checks."""
    item = Item.objects.get(pk=draft.item_id)
    if item.version != draft.item_version or not item.is_active:
        raise ClinicError(ErrorCode.VERSION_CONFLICT, "The medicine's details changed.")
    return item


def _code(error: BaseException | None) -> ErrorCode | None:
    return error.code if isinstance(error, ClinicError) else None


def _sane(w: IssueWorld) -> None:
    """No negative holding, no projection drift, no allocation without its movement."""
    assert not StockBalance.objects.filter(quantity__lt=0).exists()
    assert ledger.verify_projections() == []
    moved = set(StockMovement.objects.values_list("pk", flat=True))
    assert set(LayerAllocation.objects.values_list("movement_id", flat=True)) <= moved


def _issues_posted() -> int:
    return PostedDocument.objects.filter(doc_type="issue", purpose="post").count()


def _sys_issue(w: IssueWorld, quantity: str) -> Any:
    """A synthetic stock document (S02 harness, type SYS) issuing from batch A: a second stock
    writer that shares no number counter row with ISS."""
    return lambda: post_reference(
        w.stock.ctx(), uuid.uuid4(), doc_type=SYN_STOCK,
        lines=[Line(w.batch_a, w.pharmacy, f"-{quantity}", "issue")],
    )  # fmt: skip


def _post(w: IssueWorld, draft: IssueDraft, version: int | None = None) -> Any:
    return lambda: w.post(draft, version=version)


# --- the last unit ---------------------------------------------------------------------------


def _counter_row(prefix: str = "ISS") -> None:
    """The number counter row exists before a race, so a second posting meets a row lock, not
    the first one's uncommitted insert of the row (the S02 and S03 race rule)."""
    DocumentCounter.objects.get_or_create(prefix=prefix)


def _unlocked_scopes(pairs: Any) -> dict[tuple[object, object], StockScope]:
    """``inventory.ledger.lock_scopes`` without FOR UPDATE: the same rows, read without a lock
    (a missing one is created). An insert of an existing row (ON CONFLICT DO NOTHING) would
    wait for a transaction that updated it, so rows that exist are only read."""
    wanted = sorted({(str(item), str(location)) for item, location in pairs})
    return {
        (item, location): StockScope.objects.get_or_create(item_id=item, location_id=location)[0]
        for item, location in wanted
    }


def _unlocked_numbers(monkeypatch: pytest.MonkeyPatch) -> None:
    """``operations.kernel._next_number`` without its counter row: a test-only number that takes
    no lock, so two ISS postings no longer wait for each other on the ``ISS`` counter row."""
    taken = itertools.count(900001)
    monkeypatch.setattr(kernel, "_next_number", lambda prefix: f"{prefix}-{next(taken):06d}")


def _final_unit_race(w: IssueWorld) -> Any:
    _counter_row()
    w.receive(w.batch_a, "1")
    second_clerk = make_counter("syn-counter-2", w.stock.ctx().at)
    one, two = w.draft("1"), w.draft("1", user=second_clerk)
    race = hold_then_race(_post(w, one), lambda: w.post(two, user=second_clerk))
    two.refresh_from_db()
    return race, two


def _one_final_unit(w: IssueWorld, race: Any, two: IssueDraft) -> str:
    """One issue posted, the other refused with nothing written; returns the field the
    refusal names: ``quantity`` when the issue read stock after the first one committed and
    planned on what was left, ``line-1`` when it planned on stale stock and the ledger refused
    the line when it consumed the layers."""
    assert race.first.error is None
    assert _code(race.second.error) is ErrorCode.INSUFFICIENT_STOCK
    assert ledger.on_hand(w.batch_a, w.pharmacy) == 0
    assert _issues_posted() == 1
    assert two.status == "draft", "the refused issue is still a draft, nothing half-posted"
    _sane(w)
    assert race.second_was_blocked
    fields = list(race.second.error.field_errors)
    assert len(fields) == 1, fields
    return str(fields[0])


def test_two_issues_for_the_final_unit_post_one_and_refuse_the_other(world: IssueWorld) -> None:
    """Lock: the ``ISS`` number counter row. Each posting opens its document, and so updates
    the counter row (locked until commit), before it takes any item or stock lock: the second
    posting waits on the counter and reads stock only after the first committed. The counter
    decides this race, not the stock locks (S04 gate rounds 1 and 2, G04-02 and Y2); the
    counter row is created before the race. The experiments below take the locks away one at a
    time, in the order the issue takes them, and show what would decide without each."""
    w = world
    race, two = _final_unit_race(w)
    assert _one_final_unit(w, race, two) == "quantity"


def test_experiment_without_the_iss_counter_the_item_lock_decides(
    world: IssueWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lock removal: the counter row taken away (a test-only number that locks nothing). The
    outcome is the same: the next lock both postings take is the item row's FOR NO KEY UPDATE
    (``issues._lock_item``), which conflicts with itself, so the second still reads stock only
    after the first committed."""
    w = world
    _unlocked_numbers(monkeypatch)
    race, two = _final_unit_race(w)
    assert _one_final_unit(w, race, two) == "quantity"


def test_experiment_without_the_counter_and_the_item_lock_the_scope_lock_decides(
    world: IssueWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lock removal: the counter row and the item lock (its version check kept). The scope
    lock, taken before the FEFO read, now decides: the second still reads stock after the first
    committed."""
    w = world
    _unlocked_numbers(monkeypatch)
    monkeypatch.setattr(issues, "_lock_item", _unlocked_item)
    race, two = _final_unit_race(w)
    assert _one_final_unit(w, race, two) == "quantity"


def test_experiment_without_counter_item_and_scope_locks_the_database_stops_the_second(
    world: IssueWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lock removal: the counter row, the item lock and the ledger's scope lock everywhere in
    Python. The second issue now reads batch A's unit before the first commits and plans on
    it, waits for the first only when it touches the balance row the first updated, and then
    writes its movement under the stale scope sequence it read: the database's unique
    (scope, sequence) rule stops it with an IntegrityError instead of a clean "not enough
    stock" refusal. The final unit still goes once, but the scope lock is what turns the race
    into an ordinary refusal."""
    w = world
    _unlocked_numbers(monkeypatch)
    monkeypatch.setattr(issues, "_lock_item", _unlocked_item)
    monkeypatch.setattr(ledger, "lock_scopes", _unlocked_scopes)
    race, two = _final_unit_race(w)
    assert race.first.error is None
    assert isinstance(race.second.error, IntegrityError)
    assert "inventory_movement_sequence_unique" in str(race.second.error)
    assert ledger.on_hand(w.batch_a, w.pharmacy) == 0
    assert _issues_posted() == 1
    assert two.status == "draft"
    _sane(w)


def test_another_stock_writer_holding_the_final_unit_refuses_the_issue(world: IssueWorld) -> None:
    """Lock: the stock scope row (item, pharmacy), which the issue takes before it reads any
    balance (the experiments below, with the other writer paused mid-body, show it is the one
    that matters). The other writer (type SYS) has its own counter row; the issue waits and
    then finds nothing left."""
    w = world
    w.receive(w.batch_a, "1")
    draft = w.draft("1")
    race = hold_then_race(_sys_issue(w, "1"), _post(w, draft))
    assert race.first.error is None
    assert _code(race.second.error) is ErrorCode.INSUFFICIENT_STOCK
    assert ledger.on_hand(w.batch_a, w.pharmacy) == 0 and _issues_posted() == 0
    _sane(w)
    assert race.second_was_blocked


def test_an_issue_holding_the_final_unit_refuses_another_stock_writer(world: IssueWorld) -> None:
    w = world
    w.receive(w.batch_a, "1")
    race = hold_then_race(_post(w, w.draft("1")), _sys_issue(w, "1"))
    assert race.first.error is None
    assert _code(race.second.error) is ErrorCode.INSUFFICIENT_STOCK
    assert ledger.on_hand(w.batch_a, w.pharmacy) == 0 and _issues_posted() == 1
    _sane(w)
    assert race.second_was_blocked


# --- FEFO reads stock only under the scope lock -----------------------------------------------


def test_fefo_waits_for_the_scope_lock_and_then_takes_the_next_batch(world: IssueWorld) -> None:
    """Lock: the stock scope row, taken by the issue before it reads any balance. Batch A's last
    unit goes to the other writer, so the issue's FEFO choice, made after the wait, is B. Here
    the other writer holds after its whole body, deferred checks included; the paused race
    below is the one that attributes the outcome to a lock."""
    w = world
    w.receive(w.batch_a, "1")
    w.receive(w.batch_b, "10")
    draft = w.draft("1")
    race = hold_then_race(_sys_issue(w, "1"), _post(w, draft))
    assert race.first.error is None and race.second.error is None
    assert [b["lot"] for b in race.second.result.result["batches"]] == ["SYN-B"]
    assert ledger.on_hand(w.batch_a, w.pharmacy) == 0
    assert ledger.on_hand(w.batch_b, w.pharmacy) == 9
    _sane(w)
    assert race.second_was_blocked


def _fefo_race(w: IssueWorld, timing: str) -> Any:
    """The other writer takes batch A's last unit while the issue posts. ``held``: it waits
    after its whole body, deferred foreign-key checks included; ``paused``: it stops after its
    movements, before those checks, holding only the locks it took explicitly."""
    w.receive(w.batch_a, "1")
    w.receive(w.batch_b, "10")
    if timing == "held":
        return hold_then_race(_sys_issue(w, "1"), _post(w, w.draft("1")))
    return pause_then_race(_sys_issue(w, "1"), _post(w, w.draft("1")), at="after_movements")


def test_fefo_waits_for_a_writer_paused_after_its_movements(world: IssueWorld) -> None:
    """Lock: the stock scope row. The other writer stops before its deferred foreign-key
    checks, holding the scope it took explicitly; the issue waits for it and FEFO then takes B.
    Its item lock is FOR NO KEY UPDATE, so the writer's foreign-key FOR KEY SHARE on the item
    row, taken when it resumes, does not wait for the issue (with FOR UPDATE the two
    deadlocked: review round 1)."""
    w = world
    race = _fefo_race(w, "paused")
    assert race.first.error is None and race.second.error is None
    assert [b["lot"] for b in race.second.result.result["batches"]] == ["SYN-B"]
    assert ledger.on_hand(w.batch_a, w.pharmacy) == 0
    assert ledger.on_hand(w.batch_b, w.pharmacy) == 9
    assert race.second_was_blocked
    _sane(w)


@pytest.mark.parametrize("timing", ["held", "paused"])
def test_experiment_without_the_scope_lock_fefo_plans_on_stale_stock(
    world: IssueWorld, monkeypatch: pytest.MonkeyPatch, timing: str
) -> None:
    """Lock removal: the issue's scope lock taken away, its item lock kept. The issue reads
    batch A's unit before the other writer commits, plans on it, waits in the ledger's own
    locks (inside ``post_lines``, kept) and is refused although batch B holds ten: the wrong
    outcome the scope lock prevents, in either timing."""
    w = world
    monkeypatch.setattr(issues, "ledger", Without(ledger, lock_scopes=lambda pairs: {}))
    race = _fefo_race(w, timing)
    assert race.first.error is None
    assert _code(race.second.error) is ErrorCode.INSUFFICIENT_STOCK
    assert ledger.on_hand(w.batch_b, w.pharmacy) == 10
    _sane(w)


@pytest.mark.parametrize("timing", ["held", "paused"])
def test_experiment_without_the_item_lock_the_fefo_race_is_unchanged(
    world: IssueWorld, monkeypatch: pytest.MonkeyPatch, timing: str
) -> None:
    """Lock removal: the item lock taken away (the issue still checks the item version). The
    outcome is unchanged in either timing, so the item lock is not what keeps FEFO on fresh
    stock; it guards the item's identity (G01-22, below)."""
    w = world
    monkeypatch.setattr(issues, "_lock_item", _unlocked_item)
    race = _fefo_race(w, timing)
    assert race.first.error is None and race.second.error is None
    assert [b["lot"] for b in race.second.result.result["batches"]] == ["SYN-B"]
    assert race.second_was_blocked
    _sane(w)


# --- a pack issue against a reversal of the same item (S04 gate, G04-03) ----------------------


def _retries(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The SQL states for which the kernel decided to retry a command (a deadlock is 40P01)."""
    seen: list[str] = []
    original = kernel._is_retryable

    def spy(error: BaseException) -> bool:
        retry = original(error)
        if retry:
            seen.append(str(getattr(error.__cause__, "sqlstate", "")))
        return retry

    monkeypatch.setattr(kernel, "_is_retryable", spy)
    return seen


def _pack_issue_against_a_reversal(w: IssueWorld) -> Any:
    """An earlier pack issue (which froze the pack version) is reversed while a new pack issue
    of the same item posts; the reversal pauses after its movements, holding the scope, before
    its deferred checks take FOR KEY SHARE on the item row."""
    w.receive(w.batch_a, "50")
    earlier = w.issue("1", pack="strip")
    draft = w.draft("1", pack="strip")

    def reverse() -> Any:
        return reverse_document(
            w.stock.ctx(), key=uuid.uuid4(), document_id=earlier.document_id, reason="SYN"
        )

    return pause_then_race(reverse, _post(w, draft), at="after_movements")


def test_a_pack_issue_waits_for_a_reversal_of_the_item_without_a_deadlock(
    world: IssueWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Locks: the scope, which the issue waits for; and no item lock the reversal's deferred
    FOR KEY SHARE must wait for: the issue's item lock is FOR NO KEY UPDATE and
    ``freeze_conversion`` takes none once the pack version is frozen."""
    w = world
    retries = _retries(monkeypatch)
    race = _pack_issue_against_a_reversal(w)
    assert race.first.error is None and race.second.error is None
    assert retries == [], "no deadlock, no retry"
    assert ledger.on_hand(w.batch_a, w.pharmacy) == Decimal(40)  # 50, -10, +10, -10
    assert race.second_was_blocked
    _sane(w)


def _old_freeze_conversion(conversion: UnitConversion, *, at: Any = None) -> None:
    """``freeze_conversion`` as it was before the gate: the item FOR UPDATE every time."""
    Item.objects.select_for_update().get(pk=conversion.item_id)
    catalogue.freeze_conversion(conversion, at=at)


def test_experiment_with_the_old_pack_freeze_lock_the_two_deadlock(
    world: IssueWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lock removal, in reverse: the item FOR UPDATE put back into the pack freeze. The issue
    holds it while it waits for the reversal's scope, the reversal's deferred FOR KEY SHARE
    waits for it, and PostgreSQL breaks the deadlock (40P01); the kernel retries the victim, so
    both still post, a deadlock timeout later."""
    w = world
    monkeypatch.setattr(ledger, "freeze_conversion", _old_freeze_conversion)
    retries = _retries(monkeypatch)
    race = _pack_issue_against_a_reversal(w)
    assert "40P01" in retries
    assert race.first.error is None and race.second.error is None
    assert ledger.on_hand(w.batch_a, w.pharmacy) == Decimal(40)
    _sane(w)


# --- the draft lock (G02-18, G03-15) ----------------------------------------------------------


def test_an_edit_in_progress_makes_a_post_of_the_old_version_a_conflict(
    world: IssueWorld,
) -> None:
    """Lock: the draft row FOR UPDATE (``drafts.lock_draft``) with its version check. The post
    of version v waits for the edit to v+1 and is then refused; nothing is issued."""
    w = world
    w.receive(w.batch_a, "10")
    draft = w.draft("3")
    seen = draft.version

    def edit() -> Any:
        return issues.edit_step1(
            w.ctx().authority, draft.pk, seen, item=w.item, conversion=None, quantity="5"
        )

    race = hold_then_race(edit, _post(w, draft, version=seen))
    assert race.first.error is None
    assert _code(race.second.error) is ErrorCode.VERSION_CONFLICT
    draft.refresh_from_db()
    assert (draft.status, draft.quantity_base) == ("draft", Decimal(5))
    assert _issues_posted() == 0 and ledger.on_hand(w.batch_a, w.pharmacy) == 10
    _sane(w)
    assert race.second_was_blocked


def test_experiment_without_the_draft_lock_a_stale_version_is_posted(
    world: IssueWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lock removal: the draft read without FOR UPDATE (same status and version checks). The
    post of version v reads the committed v, issues the old quantity and commits after the
    edit: the edit is silently lost, which the draft lock prevents."""
    w = world

    def unlocked(model: Any, draft_id: object, expected_version: int) -> Any:
        found = model._default_manager.filter(pk=draft_id).first()
        if found is None or found.status != "draft" or found.version != expected_version:
            raise ClinicError(ErrorCode.VERSION_CONFLICT, "Someone else changed this draft.")
        return found

    monkeypatch.setattr(issues, "drafts", Without(drafts, lock_draft=unlocked))
    w.receive(w.batch_a, "10")
    draft = w.draft("3")
    seen = draft.version

    def edit() -> Any:
        return issues.edit_step1(
            w.ctx().authority, draft.pk, seen, item=w.item, conversion=None, quantity="5"
        )

    race = hold_then_race(edit, _post(w, draft, version=seen))
    assert race.first.error is None and race.second.error is None
    assert ledger.on_hand(w.batch_a, w.pharmacy) == 7, "three issued although the edit said five"


def test_two_keys_for_one_draft_at_once_post_it_once(world: IssueWorld) -> None:
    """Lock: the draft row FOR UPDATE; behind it the unique (source, purpose) of the posted
    document. The second key finds the draft already posted."""
    w = world
    w.receive(w.batch_a, "10")
    draft = w.draft("2")
    race = hold_then_race(
        lambda: w.post(draft, key=uuid.uuid4()), lambda: w.post(draft, key=uuid.uuid4())
    )
    assert race.first.error is None
    assert _code(race.second.error) is ErrorCode.VERSION_CONFLICT
    assert _issues_posted() == 1 and ledger.on_hand(w.batch_a, w.pharmacy) == 8
    _sane(w)
    assert race.second_was_blocked


def test_the_same_key_twice_at_once_posts_once_and_replays_once(world: IssueWorld) -> None:
    """Lock: the kernel's advisory lock on the posting key (S02)."""
    w = world
    w.receive(w.batch_a, "10")
    draft = w.draft("2")
    race = hold_then_race(_post(w, draft), _post(w, draft))
    assert race.first.error is None and race.second.error is None
    assert (race.first.result.replayed, race.second.result.replayed) == (False, True)
    assert race.second.result.document_number == race.first.result.document_number
    assert _issues_posted() == 1 and ledger.on_hand(w.batch_a, w.pharmacy) == 8
    assert race.second_was_blocked


def test_a_posting_in_progress_is_in_flight_for_its_clerk(world: IssueWorld) -> None:
    """What Operation status answers while the post runs (the clerk reconnected mid-post)."""
    w = world
    w.receive(w.batch_a, "10")
    draft = w.draft("2")
    race = hold_then_race(_post(w, draft), lambda: key_in_flight(draft.post_key, w.counter))
    assert race.first.error is None and race.second.result is True
    assert key_in_flight(draft.post_key, w.counter) is False


# --- the item lock and version (G01-22) --------------------------------------------------------


def _rename(w: IssueWorld) -> Any:
    item = Item.objects.get(pk=w.item.pk)
    return lambda: catalogue.update_item_identity(
        w.stock.ctx().authority, item, sku=item.sku, display_name=item.display_name + " X",
        strength_text=item.strength_text, dosage_form=item.dosage_form,
        expected_version=item.version,
    )  # fmt: skip


def test_an_item_edit_in_progress_makes_the_issue_a_conflict(world: IssueWorld) -> None:
    """Lock: the item row FOR NO KEY UPDATE (S01's item lock), which the edit's FOR UPDATE
    excludes, with the version step 1 saw. The issue waits for the identity change, then sees
    the new version and refuses to post."""
    w = world
    w.receive(w.batch_a, "10")
    draft = w.draft("2")
    race = hold_then_race(_rename(w), _post(w, draft))
    assert race.first.error is None
    assert _code(race.second.error) is ErrorCode.VERSION_CONFLICT
    assert _issues_posted() == 0 and ledger.on_hand(w.batch_a, w.pharmacy) == 10
    assert race.second_was_blocked


def test_experiment_without_the_item_lock_the_issue_posts_against_a_changing_item(
    world: IssueWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lock removal: the item read without a row lock (same version check). The issue reads the
    committed old version while the rename is uncommitted, so it posts against an identity
    that changes under it, which the item lock prevents."""
    w = world

    monkeypatch.setattr(issues, "_lock_item", _unlocked_item)
    w.receive(w.batch_a, "10")
    draft = w.draft("2")
    race = hold_then_race(_rename(w), _post(w, draft))
    # It still waits, later: its movement insert's foreign-key FOR KEY SHARE on the item row
    # conflicts with the rename's FOR UPDATE. By then its version check has passed.
    assert race.first.error is None and race.second.error is None
    assert Item.objects.get(pk=w.item.pk).version == draft.item_version + 1
    assert ledger.on_hand(w.batch_a, w.pharmacy) == Decimal(8)
