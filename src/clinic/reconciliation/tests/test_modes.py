"""Per-item mode and variance review level (UI-66), the mode at a count boundary, and the S04
pending queue rule for count-derived issues (G04-19 as proposed under Q-16) (S05).
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from decimal import Decimal

import pytest

from clinic.identity.testing import Clock
from clinic.issuing.pending import pending_issues
from clinic.operations.models import AuditEvent
from clinic.reconciliation import modes, periods
from clinic.reconciliation.testing import CountWorld, day, local
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db
D = Decimal


def code_of(call: Callable[[], object]) -> ErrorCode:
    with pytest.raises(ClinicError) as raised:
        call()
    return raised.value.code


def set_mode(w: CountWorld, mode: str, level: object = None, *, seen: str = "",
             seen_level: object = None) -> object:  # fmt: skip
    # The S02 poster holds clinic.configure (interim guard; item.mode is proposed).
    return modes.set_item_mode(
        w.issue.stock.ctx().authority,
        w.item.pk,
        mode=mode,
        level=level,
        expected_mode=seen,
        expected_level=seen_level,
    )


def test_an_item_mode_overrides_the_clinic_default(count_world: CountWorld) -> None:
    w = count_world
    assert modes.mode_for(w.item) == "count_derived"  # the S04 default with no setting row
    item = set_mode(w, "full_capture", "3")
    assert modes.mode_for(item) == "full_capture"  # type: ignore[arg-type]
    assert modes.variance_review_level(item) == D(3)  # type: ignore[arg-type]
    assert modes.needs_review(item, D(-3))  # type: ignore[arg-type]
    assert not modes.needs_review(item, D(2))  # type: ignore[arg-type]
    assert item.version == w.item.version  # type: ignore[attr-defined]  # drafts stay valid
    assert AuditEvent.objects.filter(action="reconciliation.item_mode.set").count() == 1
    # Back to the clinic default.
    set_mode(w, "", None, seen="full_capture", seen_level="3")
    w.item.refresh_from_db()
    assert modes.mode_for(w.item) == "count_derived"


def test_a_mode_change_is_checked(count_world: CountWorld) -> None:
    w = count_world
    assert code_of(lambda: set_mode(w, "weekly")) is ErrorCode.INVALID_VALUE
    assert code_of(lambda: set_mode(w, "full_capture", "0")) is ErrorCode.INVALID_VALUE
    assert code_of(lambda: set_mode(w, "full_capture", seen="count_derived")) is (
        ErrorCode.VERSION_CONFLICT
    )
    clerk = w.ctx(w.counter).authority
    assert code_of(
        lambda: modes.set_item_mode(clerk, w.item.pk, mode="full_capture", level=None,
                                    expected_mode="", expected_level=None)
    ) is ErrorCode.FORBIDDEN  # fmt: skip
    w.start()
    assert code_of(lambda: set_mode(w, "full_capture")) is ErrorCode.COUNT_IN_PROGRESS


def test_the_mode_changes_only_at_a_count_boundary(
    period_world: CountWorld, frozen_clock: Clock
) -> None:
    w = period_world
    frozen_clock.current = day(10, 1)
    w.receive(w.batch_a, "10")
    frozen_clock.advance(minutes=5)
    w.count({w.batch_a: "10"})  # count-derived when saved
    set_mode(w, "full_capture")
    frozen_clock.current = day(10, 8)
    second = w.count({w.batch_a: "10"})
    # The period that the first count opened keeps its mode; the next one is full capture.
    assert w.period(second).mode == "count_derived"
    assert second.mode == "full_capture"
    frozen_clock.current = day(10, 15)
    third = w.count({w.batch_a: "10"})
    assert w.period(third).mode == "full_capture"


def test_count_derived_pending_issues_leave_the_queue_once_the_period_is_confirmed(
    period_world: CountWorld, frozen_clock: Clock
) -> None:
    w = period_world
    frozen_clock.current = day(10, 1)
    w.receive(w.batch_a, "20")
    frozen_clock.advance(minutes=5)
    w.count({w.batch_a: "20"})
    frozen_clock.current = day(10, 3)
    w.issue.issue("2")  # posted pending in count-derived mode
    frozen_clock.current = day(10, 7, 20)
    w.bill(local(10, 3), "2")
    assert pending_issues().count() == 1
    frozen_clock.current = day(10, 8)
    count = w.count({w.batch_a: "18"})
    period = w.period(count)
    assert periods.compute(period).outcome == "agree"
    assert pending_issues().count() == 1  # not yet confirmed: it stays
    review = periods.acknowledge(w.ctx(w.reviewer), key=uuid.uuid4(), period_id=period.pk)
    assert pending_issues().count() == 0  # confirmed: the period checked it against the bills
    # Reopening the review puts it back.
    from clinic.operations.reversal import reverse_document

    reverse_document(
        w.ctx(w.reviewer), key=uuid.uuid4(), document_id=review.document_id, reason="SYN reopen"
    )
    assert pending_issues().count() == 1


def test_full_capture_pending_issues_stay_until_linked(
    period_world: CountWorld, frozen_clock: Clock
) -> None:
    w = period_world
    w.set_mode("full_capture")
    frozen_clock.current = day(10, 1)
    w.receive(w.batch_a, "20")
    frozen_clock.advance(minutes=5)
    w.count({w.batch_a: "20"})
    frozen_clock.current = day(10, 3)
    w.issue.issue("2")  # pending: bill to be written later
    frozen_clock.current = day(10, 8)
    count = w.count({w.batch_a: "18"})
    periods.acknowledge(w.ctx(w.reviewer), key=uuid.uuid4(), period_id=w.period(count).pk)
    assert pending_issues().count() == 1
