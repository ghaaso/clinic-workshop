"""Fault injection with real commits on every S05 command (S05; T13): a failure at any
checkpoint a command passes rolls the whole command back (no document, movement, count,
period, assignment, review, case, event, operation record or audit row changes), and the same
request then succeeds once. A checkpoint a command never reaches would make its test fail, so
each list is exactly the checkpoints that command passes. Closed accounting periods refuse the
posting commands.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import date
from typing import Any

import pytest

from clinic.catalogue.models import Item
from clinic.identity.testing import Clock
from clinic.inventory import ledger
from clinic.inventory.models import StockBalance, StockLayer, StockMovement, StockScope
from clinic.operations import faults
from clinic.operations.faults import InjectedFault
from clinic.operations.models import AuditEvent, OperationRecord, PostedDocument
from clinic.operations.periods import close_period
from clinic.reconciliation import adjustments, cases, counts, modes, periods
from clinic.reconciliation.models import (
    AdjustmentDraft,
    BoundaryAssignment,
    CaseEvent,
    Count,
    CountLine,
    CountSetAside,
    DiscrepancyCase,
    PeriodReview,
    ReconciliationPeriod,
)
from clinic.reconciliation.testing import CountWorld, build_count_world, day, local
from clinic.shared.errors import ClinicError, ErrorCode

KERNEL = ("after_document", "after_audit", "after_operation_record", "before_commit")
STOCK = ("after_document", "after_movements", "adjustment.after_lines", *KERNEL[1:])


@pytest.fixture
def world(committed_db: None, frozen_clock: Clock) -> CountWorld:
    frozen_clock.current = day(9, 1)
    w = build_count_world(frozen_clock.now())
    frozen_clock.current = day(10, 1)
    w.receive(w.batch_a, "20")
    frozen_clock.advance(minutes=5)
    return w


def _state() -> tuple[object, ...]:
    return (
        PostedDocument.objects.count(),
        StockMovement.objects.count(),
        tuple(StockBalance.objects.order_by("pk").values_list("quantity", flat=True)),
        tuple(StockLayer.objects.order_by("pk").values_list("remaining", flat=True)),
        tuple(StockScope.objects.order_by("pk").values_list("gate_reference", flat=True)),
        tuple(Count.objects.order_by("pk").values_list("status", "version")),
        CountLine.objects.count(),
        tuple(AdjustmentDraft.objects.order_by("pk").values_list("status", flat=True)),
        ReconciliationPeriod.objects.count(),
        BoundaryAssignment.objects.count(),
        PeriodReview.objects.count(),
        CountSetAside.objects.count(),
        tuple(DiscrepancyCase.objects.order_by("pk").values_list("version", "status")),
        CaseEvent.objects.count(),
        tuple(
            Item.objects.order_by("pk").values_list("reconciliation_mode", "variance_review_level")
        ),
        OperationRecord.objects.count(),
        AuditEvent.objects.count(),
    )


def _fails_then_succeeds(point: str, call: Callable[[], Any]) -> Any:
    before = _state()
    with faults.inject(faults.fail_at(point)), pytest.raises(InjectedFault):
        call()
    assert _state() == before, point
    result = call()
    assert ledger.verify_projections() == []
    return result


@pytest.mark.parametrize("point", ["count.after_count", "count.after_gate", "count.after_snapshot"])
def test_count_start(world: CountWorld, point: str) -> None:
    key = uuid.uuid4()
    count = _fails_then_succeeds(point, lambda: world.start(key=key))
    assert count.status == "draft"


@pytest.mark.parametrize(
    "point", ["after_document", "count.after_release", "count.after_followups", *KERNEL[1:]]
)
def test_count_save(world: CountWorld, frozen_clock: Clock, point: str) -> None:
    w = world
    w.count({w.batch_a: "20"})  # the first count, so the next one opens a period and a case
    frozen_clock.current = day(10, 8)
    count = w.start()
    w.observe(count, w.batch_a, "18")
    count.refresh_from_db()
    seen = count.version
    _fails_then_succeeds(
        point, lambda: counts.save(w.ctx(), key=count.post_key, count_id=count.pk, version=seen)
    )
    assert ReconciliationPeriod.objects.count() == 1
    assert DiscrepancyCase.objects.count() == 1


def test_count_cancel(world: CountWorld) -> None:
    w = world
    count = w.start()
    _fails_then_succeeds(
        "count.after_release",
        lambda: counts.cancel(w.ctx().authority, count.pk, count.version, reason="SYN mistake"),
    )


@pytest.mark.parametrize("point", STOCK)
def test_non_count_adjustment(world: CountWorld, point: str) -> None:
    w = world
    draft = adjustments.prepare(
        w.ctx(w.reviewer).authority,
        reason="damage_after_acceptance",
        batch=w.batch_a,
        location=w.pharmacy,
        quantity="2",
        evidence="SYN broken strip",
    )
    key = uuid.uuid4()
    _fails_then_succeeds(
        point,
        lambda: adjustments.post(
            w.ctx(w.second_reviewer), key=key, draft_id=draft.pk, version=draft.version
        ),
    )
    assert ledger.on_hand(w.batch_a, w.pharmacy) == 18


@pytest.mark.parametrize("point", STOCK)
def test_count_correction(world: CountWorld, point: str) -> None:
    w = world
    count = w.count({w.batch_a: "19"})
    key = uuid.uuid4()
    _fails_then_succeeds(
        point,
        lambda: adjustments.apply_count(w.ctx(w.reviewer), key=key, count_id=count.pk),
    )
    assert ledger.on_hand(w.batch_a, w.pharmacy) == 19


def _period(w: CountWorld, clock: Clock, *, boundary: bool = False) -> tuple[Count, Any]:
    w.count({w.batch_a: "20"})
    clock.current = day(10, 7, 20)
    w.bill(local(10, 3), "2")
    clock.current = day(10, 8)
    count = w.count({w.batch_a: "17"})
    line = w.bill(local(10, 8), "1") if boundary else None
    return count, line


@pytest.mark.parametrize("point", ["after_document", "boundary.after_document", *KERNEL[1:]])
def test_boundary_assignment(world: CountWorld, frozen_clock: Clock, point: str) -> None:
    w = world
    count, line = _period(w, frozen_clock, boundary=True)
    key = uuid.uuid4()
    _fails_then_succeeds(
        point,
        lambda: periods.assign_boundary(
            w.ctx(w.reviewer), key=key, bill_line_id=line.pk, count_id=count.pk, side="before"
        ),
    )
    assert periods.compute(w.period(count)).is_complete


@pytest.mark.parametrize("point", ["after_document", "period.after_document", *KERNEL[1:]])
def test_acknowledgement(world: CountWorld, frozen_clock: Clock, point: str) -> None:
    w = world
    count, _ = _period(w, frozen_clock)
    key = uuid.uuid4()
    _fails_then_succeeds(
        point,
        lambda: periods.acknowledge(w.ctx(w.reviewer), key=key, period_id=w.period(count).pk),
    )
    assert periods.compute(w.period(count)).state == "acknowledged"


@pytest.mark.parametrize("point", STOCK)
def test_count_derived_usage(world: CountWorld, frozen_clock: Clock, point: str) -> None:
    w = world
    count, _ = _period(w, frozen_clock)
    key = uuid.uuid4()
    _fails_then_succeeds(
        point,
        lambda: periods.post_usage(w.ctx(w.reviewer), key=key, period_id=w.period(count).pk),
    )
    assert ledger.on_hand(w.batch_a, w.pharmacy) == 17


def test_set_aside(world: CountWorld) -> None:
    w = world
    count = w.count({w.batch_a: "20"})
    _fails_then_succeeds(
        "count.after_set_aside",
        lambda: periods.set_aside(w.ctx(w.reviewer).authority, count.pk, reason="SYN"),
    )


def test_item_mode(world: CountWorld) -> None:
    w = world
    _fails_then_succeeds(
        "item_mode.after_update",
        lambda: modes.set_item_mode(
            w.issue.stock.ctx().authority, w.item.pk, mode="full_capture", level="5",
            expected_mode="", expected_level=None,
        ),
    )  # fmt: skip


def _case(w: CountWorld) -> DiscrepancyCase:
    w.count({w.batch_a: "19"})
    return DiscrepancyCase.objects.get()


def _fresh(case: DiscrepancyCase) -> DiscrepancyCase:
    case.refresh_from_db()
    return case


@pytest.mark.parametrize(
    "action",
    ["notify", "owner", "bill_track", "cash", "cause", "bill_link", "close"],
)
def test_case_actions(world: CountWorld, frozen_clock: Clock, action: str) -> None:
    w = world
    case = _case(w)
    a = w.ctx(w.reviewer).authority
    missing = None
    if action == "bill_link":
        frozen_clock.advance(hours=1)
        missing = w.bill(local(10, 1), "1", bill_type="missing_medicine")
    if action == "close":
        cases.set_bill_track(a, case.pk, case.version, track="none")
        cases.report_cash(a, case.pk, _fresh(case).version, explanation="unknown")
    v = _fresh(case).version
    calls: dict[str, Callable[[], Any]] = {
        "notify": lambda: cases.notify(a, case.pk, v, recipients="SYN Coordinator", note=""),
        "owner": lambda: cases.set_owner(a, case.pk, v, owner=w.second_reviewer),
        "bill_track": lambda: cases.set_bill_track(a, case.pk, v, track="none"),
        "cash": lambda: cases.report_cash(a, case.pk, v, explanation="not_collected"),
        "cause": lambda: cases.record_cause(a, case.pk, v, cause="count_error"),
        "bill_link": lambda: cases.link_bill(a, case.pk, v, bill_line_id=missing.pk),  # type: ignore[union-attr]
        "close": lambda: cases.close(
            a, case.pk, v, outcome="closed_unexplained", reason="SYN not traced"
        ),
    }
    _fails_then_succeeds("case.after_event", calls[action])


def test_closed_periods_refuse_s05_postings(world: CountWorld, frozen_clock: Clock) -> None:
    """Every S05 document posts on the business date it is made. With that date closed (the
    clock set back behind a close, which only a test can do), each S05 posting command refuses
    with PERIOD_CLOSED and changes nothing."""
    w = world
    count, _ = _period(w, frozen_clock)  # counts on 1 and 8 October, a bill on 3 October
    frozen_clock.advance(minutes=1)  # what follows came after the closing observation
    draft = adjustments.prepare(
        w.ctx(w.reviewer).authority,
        reason="expiry_disposal",
        batch=w.batch_a,
        location=w.pharmacy,
        quantity="1",
        evidence="SYN expired",
    )
    open_count = w.start(key=uuid.uuid4())
    w.observe(open_count, w.batch_a, "17")
    open_count.refresh_from_db()
    frozen_clock.current = day(10, 9)
    close_period(w.issue.stock.ctx().authority, through=date(2026, 10, 8), reason="SYN close")
    frozen_clock.current = day(10, 8, 12)
    period_id = w.period(count).pk
    calls: list[Callable[[], Any]] = [
        lambda: counts.save(
            w.ctx(), key=open_count.post_key, count_id=open_count.pk, version=open_count.version
        ),
        lambda: adjustments.post(
            w.ctx(w.second_reviewer), key=uuid.uuid4(), draft_id=draft.pk, version=draft.version
        ),
        lambda: periods.acknowledge(w.ctx(w.reviewer), key=uuid.uuid4(), period_id=period_id),
        lambda: periods.post_usage(w.ctx(w.reviewer), key=uuid.uuid4(), period_id=period_id),
    ]
    before = _state()
    for call in calls:
        with pytest.raises(ClinicError) as raised:
            call()
        assert raised.value.code is ErrorCode.PERIOD_CLOSED
    assert _state() == before
