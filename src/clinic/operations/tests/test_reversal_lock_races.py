"""A reversal and a posting that relies on its original: the retried deadlock that stays
(kernel follow-up, G04-18; recorded, not fixed).

A posting that consumes a receipt's layer records that it depends on the receipt's document;
Django checks that foreign key when the kernel forces the deferred checks, with FOR KEY SHARE
on the receipt's document row. The reversal locks that row FOR UPDATE before it waits for the
posting's stock scope, so the two wait for each other; PostgreSQL breaks the deadlock by
aborting the reversal, which waited first, and the kernel retries it: it then finds the layer
used and is refused. The outcome is right; the cost is one deadlock timeout and one retry.

Why it stays: S08 waits for a reversal in flight by taking the version documents FOR KEY SHARE
(D08-19), which only the reversal's FOR UPDATE blocks. The reversal can lock its original FOR
NO KEY UPDATE (which a foreign-key check passes) only together with S08 moving those reads to
FOR SHARE; proposed to the root. When that lands, this test's retry list becomes empty.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from clinic.identity.testing import Clock
from clinic.issuing.testing import pause_then_race
from clinic.operations import kernel
from clinic.operations.reversal import reverse_document
from clinic.operations.testing import (
    Line,
    StockWorld,
    build_world,
    make_poster,
    post_reference,
)
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.serial


@pytest.fixture
def committed_world(committed_db: None, frozen_clock: Clock) -> StockWorld:
    return build_world(make_poster(at=frozen_clock.now()), frozen_clock.now())


def retries(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    """The SQLSTATE of every failure the kernel retries from now on (a deadlock is 40P01)."""
    seen: list[object] = []
    original = kernel._is_retryable

    def recording(error: BaseException) -> bool:
        if original(error):
            seen.append(getattr(error.__cause__, "sqlstate", None))
            return True
        return False

    monkeypatch.setattr(kernel, "_is_retryable", recording)
    return seen


def _code(error: BaseException | None) -> ErrorCode | None:
    return error.code if isinstance(error, ClinicError) else None


def test_an_issue_of_a_receipt_and_its_reversal_deadlock_once_and_end_right(
    committed_world: StockWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The issue stops after its movements (holding the scope, its dependency on the receipt
    written, the foreign-key check not yet made); the reversal locks the receipt's document and
    waits for the scope; the issue's foreign-key check then waits for the reversal."""
    world = committed_world
    receipt = post_reference(
        world.ctx(), uuid.uuid4(), lines=[Line(world.batch_a, world.pharmacy, "5")]
    )
    seen = retries(monkeypatch)

    def issue() -> Any:
        return post_reference(
            world.ctx(), uuid.uuid4(), lines=[Line(world.batch_a, world.pharmacy, "-2", "issue")]
        )

    def reverse() -> Any:
        return reverse_document(
            world.ctx(), key=uuid.uuid4(), document_id=receipt.document_id, reason="SYN"
        )

    race = pause_then_race(issue, reverse, at="after_movements")
    assert seen == ["40P01"], "one deadlock, broken by PostgreSQL and retried by the kernel"
    assert race.first.error is None
    assert _code(race.second.error) is ErrorCode.DEPENDENT_POSTINGS
    assert race.second_was_blocked
