"""Two-connection races on the count gate and on a case, with real commits (S05; T06, T07,
T13).

Each race names the lock it depends on and is paired with a lock-removal experiment: the same
race with that one lock taken away (a test-only stand-in for the locking call) must then go
wrong in the way the lock prevents, or say plainly what decides instead. The posting-first
order of the gate race depends on the same scope lock as the count-first order and has no
experiment of its own. ``second_was_blocked``
is timing evidence on this machine; the asserted outcomes do not depend on timing. These tests
do not prove that no other interleaving exists and say nothing about production load.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from decimal import Decimal
from typing import Any

import pytest
from django.db import IntegrityError

from clinic.identity.testing import Clock
from clinic.inventory import ledger
from clinic.inventory.models import StockMovement, StockScope
from clinic.issuing.testing import pause_then_race
from clinic.reconciliation import adjustments, cases, counts
from clinic.reconciliation.models import Count, CountScope, DiscrepancyCase
from clinic.reconciliation.testing import CountWorld, build_count_world
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.serial

D = Decimal


@pytest.fixture
def world(committed_db: None, frozen_clock: Clock) -> CountWorld:
    w = build_count_world(frozen_clock.now())
    w.receive(w.batch_a, "75")
    return w


def _code(error: BaseException | None) -> ErrorCode | None:
    return error.code if isinstance(error, ClinicError) else None


def _unlocked_scopes(
    pairs: Iterable[tuple[object, object]],
) -> dict[tuple[object, object], StockScope]:
    """``ledger.lock_scopes`` without FOR UPDATE: the same rows and the same gate check, read
    as committed when the call runs. Only missing rows are inserted: the ledger's
    ``ON CONFLICT DO NOTHING`` insert waits on a row another transaction is updating, which
    would be a second, accidental lock on the same rows."""
    wanted = sorted({(str(item), str(location)) for item, location in pairs})
    existing = {
        (str(item), str(location))
        for item, location in StockScope.objects.values_list("item_id", "location_id")
    }
    StockScope.objects.bulk_create(
        [StockScope(item_id=i, location_id=loc) for i, loc in wanted if (i, loc) not in existing]
    )
    scopes: dict[tuple[object, object], StockScope] = {
        (item, location): StockScope.objects.get(item_id=item, location_id=location)
        for item, location in wanted
    }
    for scope in scopes.values():
        if scope.gate_reference is not None:
            raise ClinicError(ErrorCode.COUNT_IN_PROGRESS, "This item is being counted.")
    return scopes


# --- the count gate against a posting ---------------------------------------------------------


def test_a_count_start_in_progress_makes_a_posting_wait_and_then_refuses_it(
    world: CountWorld,
) -> None:
    """Lock: the item's ``StockScope`` rows. Starting a count locks them FOR UPDATE in the
    ledger's order and sets the gate before it commits; a posting locks the same rows first
    (``ledger.lock_scopes``), so it waits, then reads the committed gate: COUNT_IN_PROGRESS."""
    w = world
    race = pause_then_race(lambda: w.start(), lambda: w.issue.issue("3"), at="count.after_gate")
    assert race.first.error is None
    assert race.second_was_blocked
    assert _code(race.second.error) is ErrorCode.COUNT_IN_PROGRESS
    assert not StockMovement.objects.filter(kind="issue").exists()
    assert ledger.on_hand(w.batch_a, w.pharmacy) == D(75)


def test_experiment_without_the_scope_lock_a_posting_slips_into_an_active_count(
    world: CountWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lock removal: ``ledger.lock_scopes`` read without FOR UPDATE (for the count and the
    posting alike). The posting reads the gate before the count commits it, sees none, and posts:
    an issue movement lands after the count's cutoff while the count is still in progress, so
    the count's snapshot no longer matches the shelf it is counting. This is what the lock
    prevents. (The posting still waits for the count's own UPDATE of the scope row before it
    writes its sequence, which is why it would land after the cutoff rather than failing.)

    Changed expectation (kernel follow-up, G05-24, S05 proposal 13): since inventory 0007 the
    database refuses a movement into a gated scope, so the posting that slips past the
    unlocked read is now refused by ``clinic_movement_sequence`` at its insert (an
    IntegrityError naming the count's gate) instead of landing after the cutoff. The scope lock
    is what gives the posting the plain COUNT_IN_PROGRESS answer; the trigger is the backstop."""
    w = world
    monkeypatch.setattr(ledger, "lock_scopes", _unlocked_scopes)
    race = pause_then_race(lambda: w.start(), lambda: w.issue.issue("3"), at="count.after_gate")
    assert race.first.error is None
    assert isinstance(race.second.error, IntegrityError)
    assert "is gated by count" in str(race.second.error)
    count = Count.objects.get()
    assert count.status == "draft"
    assert not StockMovement.objects.filter(kind="issue").exists()


def test_a_posting_in_progress_makes_a_count_start_wait_and_snapshot_after_it(
    world: CountWorld,
) -> None:
    """The other order, same lock: a posting holding the scope row (stopped after its
    movements) makes the count start wait; the count then snapshots the committed book with the
    issue in it, and its cutoff covers the issue's movement."""
    w = world
    race = pause_then_race(lambda: w.issue.issue("3"), lambda: w.start(), at="after_movements")
    assert race.first.error is None and race.second.error is None
    assert race.second_was_blocked
    count = Count.objects.get()
    line = count.lines.get(batch=w.batch_a)
    assert line.book_quantity == D(72)
    issue = StockMovement.objects.get(kind="issue")
    assert CountScope.objects.get(count=count, location=w.pharmacy).cutoff_sequence >= (
        issue.sequence
    )


# --- two reviewers on one case ----------------------------------------------------------------


def _case(w: CountWorld) -> DiscrepancyCase:
    """A first count's difference opens a count case; its tracks get dispositions."""
    w.count({w.batch_a: "73"})
    case = DiscrepancyCase.objects.get()
    authority = w.ctx(w.reviewer).authority
    cases.set_bill_track(authority, case.pk, case.version, track="none")
    case.refresh_from_db()
    cases.report_cash(authority, case.pk, case.version, explanation="unknown")
    case.refresh_from_db()
    return case


def _close(w: CountWorld, user: object, case: DiscrepancyCase, reason: str) -> object:
    return cases.close(
        w.ctx(user).authority,  # type: ignore[arg-type]
        case.pk,
        case.version,
        outcome="closed_unexplained",
        reason=reason,
    )


def test_two_reviewers_closing_one_case_close_it_once(world: CountWorld) -> None:
    """Lock: the case row FOR UPDATE (``cases._lock_case``), then the version each reviewer
    saw. The second waits for the first, then finds the version moved on: VERSION_CONFLICT."""
    w = world
    case = _case(w)
    race = pause_then_race(
        lambda: _close(w, w.reviewer, case, "SYN first"),
        lambda: _close(w, w.second_reviewer, case, "SYN second"),
        at="case.after_event",
    )
    assert race.first.error is None
    assert race.second_was_blocked
    assert _code(race.second.error) is ErrorCode.VERSION_CONFLICT
    case.refresh_from_db()
    assert (case.status, case.closure_reason) == ("closed_unexplained", "SYN first")
    assert case.events.filter(kind="closed").count() == 1


def _unlocked_case(case_id: uuid.UUID | str, version: int) -> DiscrepancyCase:
    """``cases._lock_case`` without FOR UPDATE: the same version check on a plain read."""
    case = DiscrepancyCase.objects.get(pk=case_id)
    if case.version != version:
        raise ClinicError(ErrorCode.VERSION_CONFLICT, "Someone else changed this case.")
    return case


def test_experiment_without_the_case_lock_a_second_close_is_stopped_only_by_the_trigger(
    world: CountWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lock removal: the case row read without FOR UPDATE. The second reviewer reads the old
    version and passes the check; its UPDATE then waits for the first and meets the closed row,
    and the database guard (a closed case never changes) refuses it. The application's own
    check no longer decides."""
    w = world
    case = _case(w)
    monkeypatch.setattr(cases, "_lock_case", _unlocked_case)
    race = pause_then_race(
        lambda: _close(w, w.reviewer, case, "SYN first"),
        lambda: _close(w, w.second_reviewer, case, "SYN second"),
        at="case.after_event",
    )
    assert race.first.error is None
    assert race.second.error is not None
    assert _code(race.second.error) is None  # a database error, not VERSION_CONFLICT
    assert "closed case never changes" in str(race.second.error)


def _cause(w: CountWorld, user: object, case: DiscrepancyCase, cause: str) -> object:
    return cases.record_cause(
        w.ctx(user).authority,  # type: ignore[arg-type]
        case.pk,
        case.version,
        cause=cause,
    )


def test_two_reviewers_recording_a_cause_do_not_overwrite_each_other(world: CountWorld) -> None:
    """Lock: the case row FOR UPDATE and the version. The second reviewer's cause is refused
    (VERSION_CONFLICT) instead of silently replacing the first."""
    w = world
    case = _case(w)
    race = pause_then_race(
        lambda: _cause(w, w.reviewer, case, "count_error"),
        lambda: _cause(w, w.second_reviewer, case, "bill_not_written"),
        at="case.after_event",
    )
    assert race.first.error is None
    assert _code(race.second.error) is ErrorCode.VERSION_CONFLICT
    case.refresh_from_db()
    assert case.cause == "count_error"


def test_experiment_without_the_case_lock_a_cause_is_lost(
    world: CountWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lock removal: both reviewers pass the version check on the old row; the second's write
    replaces the first's cause after it commits (a lost update), and both events claim the same
    version step."""
    w = world
    case = _case(w)
    seen = case.version
    monkeypatch.setattr(cases, "_lock_case", _unlocked_case)
    race = pause_then_race(
        lambda: _cause(w, w.reviewer, case, "count_error"),
        lambda: _cause(w, w.second_reviewer, case, "bill_not_written"),
        at="case.after_event",
    )
    assert race.first.error is None and race.second.error is None
    case.refresh_from_db()
    assert case.cause == "bill_not_written"  # the first reviewer's cause is gone
    assert case.version == seen + 1  # two changes, one version step
    assert case.events.filter(kind="cause").count() == 2


# --- an earlier count's correction against a later count (gate G05-02) ------------------------


def _unlocked_applicable(ctx: object, count_id: uuid.UUID) -> Count:
    """``adjustments.lock_applicable`` without FOR UPDATE on the count row: the same checks on
    a plain read."""
    count = Count.objects.get(pk=count_id)
    if count.status != "posted":
        raise ClinicError(ErrorCode.INVALID_VALUE, "Only a saved count's differences apply.")
    return count


def _later_count_race(w: CountWorld, frozen_clock: Clock) -> tuple[Count, Count, Any]:
    """Count A (73 of 75) is saved; an hour later count B is started and observed (73). A's
    correction is applied by a reviewer, stopped after its document (past the early
    "superseded" check, before the scope locks), while B is saved."""
    first = w.count({w.batch_a: "73"})
    frozen_clock.advance(hours=1)
    later = w.start()
    w.observe(later, w.batch_a, "73")
    race = pause_then_race(
        lambda: w.apply(first, user=w.second_reviewer),
        lambda: w.save(later),
        at="after_document",
    )
    later.refresh_from_db()
    return first, later, race


def test_a_later_count_saved_during_an_earlier_counts_correction_never_doubles_it(
    world: CountWorld, frozen_clock: Clock
) -> None:
    """Locks: A's count row FOR UPDATE (``adjustments.lock_applicable``) and the item's scope
    rows (``adjustments.lock_fresh``). Observed here, three runs out of three: B's save waits
    while the correction holds A (where exactly it waits is not established; its period's
    deferred key-share check on A is one candidate), the correction resumes, meets B's gate
    (still set, B has not committed) and is refused with COUNT_IN_PROGRESS, and B is saved.
    Nothing is applied twice. A deadlock between B's key-share on A and the correction's scope
    locks is conceivable in another timing; it was not observed, and the assertion allows it
    (PostgreSQL would fail one of the two, and neither outcome applies a difference twice)."""
    w = world
    _first, _later, race = _later_count_race(w, frozen_clock)
    assert race.second_was_blocked
    adjustments_posted = StockMovement.objects.filter(kind="adjustment").count()
    assert adjustments_posted == 0
    assert ledger.on_hand(w.batch_a, w.pharmacy) == D(75)
    failures = [race.first.error, race.second.error]
    assert any(error is not None for error in failures)
    assert all(
        error is None
        or _code(error) is ErrorCode.COUNT_IN_PROGRESS
        or "deadlock" in str(error).lower()
        for error in failures
    ), failures


def test_experiment_without_the_count_row_lock_the_recheck_under_the_scopes_decides(
    world: CountWorld, frozen_clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lock removal: A's row read without FOR UPDATE. B is saved while the correction is
    stopped; the correction then takes the scopes and finds B, which supersedes A
    (``counts.require_current``): refused, nothing posted."""
    w = world
    monkeypatch.setattr(adjustments, "lock_applicable", _unlocked_applicable)
    _first, later, race = _later_count_race(w, frozen_clock)
    assert race.second.error is None
    assert later.status == "posted"
    assert _code(race.first.error) is ErrorCode.INVALID_VALUE
    assert "supersedes" in str(race.first.error)
    assert not StockMovement.objects.filter(kind="adjustment").exists()


def test_experiment_without_the_row_lock_and_the_recheck_a_difference_is_applied_twice(
    world: CountWorld, frozen_clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both removed: A's -2 is posted after B's cutoff, then B's own -2 (B saw 75 at its
    cutoff) is applied on top. The book ends at 71 while the shelf holds 73: what the row lock
    and the re-check prevent. (Full capture, so B's difference is applied as a correction.)"""
    w = world
    w.set_mode("full_capture")
    monkeypatch.setattr(adjustments, "lock_applicable", _unlocked_applicable)
    monkeypatch.setattr(counts, "require_current", lambda count: None)
    _first, later, race = _later_count_race(w, frozen_clock)
    assert race.first.error is None and race.second.error is None
    assert ledger.on_hand(w.batch_a, w.pharmacy) == D(73)
    w.apply(later, user=w.second_reviewer)
    assert ledger.on_hand(w.batch_a, w.pharmacy) == D(71)
