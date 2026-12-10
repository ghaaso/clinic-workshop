"""Period reconciliation: REC-01 to REC-07 in both modes where defined, boundary lines,
Incomplete, review, staleness and the bill dependencies (S05; T06, T07; A15 PROPOSED).

Item names are synthetic. REC-01 to REC-04 copy the arithmetic of the doctor's REPORTED,
unverified video examples and prove nothing about the clinic; REC-05 to REC-07 are synthetic.
Every expected figure is written out by hand.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from decimal import Decimal

import pytest

from clinic.finance.models import CashReceipt, Journal, Obligation
from clinic.identity.testing import Clock
from clinic.inventory.ledger import on_hand
from clinic.inventory.models import StockMovement
from clinic.issuing.models import BillLine
from clinic.operations.models import PostedDocument
from clinic.operations.reversal import reverse_document
from clinic.reconciliation import adjustments, periods
from clinic.reconciliation.models import Count, DiscrepancyCase, ReconciliationPeriod
from clinic.reconciliation.testing import CountWorld, day, local
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db
D = Decimal


def code_of(call: Callable[[], object]) -> ErrorCode:
    with pytest.raises(ClinicError) as raised:
        call()
    return raised.value.code


def figures(period: ReconciliationPeriod) -> dict[str, str]:
    return periods.compute(period).figures.as_dict()


def money_rows() -> tuple[int, ...]:
    return (Journal.objects.count(), Obligation.objects.count(), CashReceipt.objects.count())


def opening(w: CountWorld, clock: Clock, quantity: str, *, on: tuple[int, int] = (10, 1)) -> Count:
    """Stock in and the opening count (no difference), at 09:00 on ``on``."""
    clock.current = day(*on)
    w.receive(w.batch_a, quantity)
    clock.advance(minutes=5)
    return w.count({w.batch_a: quantity})


def closing(w: CountWorld, clock: Clock, quantity: str, *, on: tuple[int, int] = (10, 8)) -> Count:
    clock.current = day(*on)
    return w.count({w.batch_a: quantity})


def usage(w: CountWorld, count: Count, *, user: object | None = None) -> object:
    return periods.post_usage(
        w.ctx(user or w.reviewer),  # type: ignore[arg-type]
        key=uuid.uuid4(),
        period_id=w.period(count).pk,
    )


def bills(w: CountWorld, clock: Clock, *quantities: str, start: int = 3) -> list[BillLine]:
    """One ordinary bill per quantity, dated 3, 4, ... October (inside 1 to 8 October) and
    recorded on the evening of 7 October (a bill date is never in the future)."""
    clock.current = day(10, 7, 20)
    return [w.bill(local(10, start + n), q) for n, q in enumerate(quantities)]


# --- REC-01 -----------------------------------------------------------------------------------


def test_rec01_count_derived_unbilled_usage(period_world: CountWorld, frozen_clock: Clock) -> None:
    w = period_world
    opening(w, frozen_clock, "20")
    frozen_clock.current = day(10, 2)
    w.receive(w.batch_a, "17")  # O plus receipts 37
    bills(w, frozen_clock, "1", "1", "1", "1", "1", "1", start=2)
    count = closing(w, frozen_clock, "30")
    period = w.period(count)
    assert period.mode == "count_derived"
    rec = periods.compute(period)
    assert rec.is_complete
    f = rec.figures
    assert (f.opening, f.receipts, f.closing) == (D(20), D(17), D(30))
    assert (f.usage, f.billed, f.unmatched) == (D(7), D(6), D(1))
    assert rec.outcome == "unbilled_usage"
    before = money_rows()
    outcome = usage(w, count)
    result = outcome.result  # type: ignore[attr-defined]
    assert (result["usage"], result["unresolved"]) == ("6", "-1")
    reasons = sorted(
        (m.reason, m.delta)
        for m in StockMovement.objects.filter(document_id=outcome.document_id)  # type: ignore[attr-defined]
    )
    assert reasons == [("count_correction", D(-1)), ("count_derived_usage", D(-6))]
    assert on_hand(w.batch_a, w.pharmacy) == D(30)  # the book ends at the observed 30
    assert money_rows() == before  # no bill, cash or payable is created
    assert periods.compute(period).state == "posted"


def test_rec01_full_capture_stock_variance(period_world: CountWorld, frozen_clock: Clock) -> None:
    w = period_world
    w.set_mode("full_capture")
    opening(w, frozen_clock, "20")
    frozen_clock.current = day(10, 2)
    w.receive(w.batch_a, "17")
    for n in range(6):
        frozen_clock.current = day(10, 3 + n % 4, 10 + n)
        w.issue.issue("1", book="SYN-BOOK-A", number=f"SYN-I{n}")  # six linked issues
    count = closing(w, frozen_clock, "30")
    rec = periods.compute(w.period(count))
    f = rec.figures
    assert (f.issues_referenced, f.issues_pending, f.expected) == (D(6), D(0), D(31))
    assert (f.variance, f.usage, f.billed, f.unmatched) == (D(-1), D(7), D(6), D(1))
    assert rec.outcome == "stock_variance"
    # The same case as the count-derived variant: quantity 1, cause unknown (gate G05-12).
    case = DiscrepancyCase.objects.get()
    assert (case.outcome, case.quantity, case.cause) == ("stock_variance", D(1), "unknown")
    # Full capture applies the count's difference from the count review, not as usage.
    assert code_of(lambda: usage(w, count)) is ErrorCode.INVALID_VALUE
    w.apply(count)
    assert on_hand(w.batch_a, w.pharmacy) == D(30)
    movement = StockMovement.objects.get(kind="adjustment")
    assert (movement.reason, movement.delta) == ("count_correction", D(-1))


# --- REC-02 and REC-03 ------------------------------------------------------------------------


def test_rec02_quantities_agree(period_world: CountWorld, frozen_clock: Clock) -> None:
    w = period_world
    opening(w, frozen_clock, "29")
    bills(w, frozen_clock, "3", "2", "4")
    count = closing(w, frozen_clock, "20")
    rec = periods.compute(w.period(count))
    assert (rec.figures.usage, rec.figures.billed, rec.figures.unmatched) == (D(9), D(9), D(0))
    assert rec.outcome == "agree"


def test_rec02_full_capture_quantities_agree(period_world: CountWorld, frozen_clock: Clock) -> None:
    w = period_world
    w.set_mode("full_capture")
    opening(w, frozen_clock, "29")
    frozen_clock.current = day(10, 3)
    w.issue.issue("9", book="SYN-BOOK-A", number="SYN-I1")
    count = closing(w, frozen_clock, "20")
    rec = periods.compute(w.period(count))
    f = rec.figures
    assert (f.expected, f.variance, f.usage, f.billed, f.unmatched) == (
        D(20),
        D(0),
        D(9),
        D(9),
        D(0),
    )
    assert rec.outcome == "agree"


def test_rec03_two_unmatched(period_world: CountWorld, frozen_clock: Clock) -> None:
    w = period_world
    opening(w, frozen_clock, "30")
    bills(w, frozen_clock, "10", "12")
    count = closing(w, frozen_clock, "6")
    rec = periods.compute(w.period(count))
    assert (rec.figures.usage, rec.figures.billed, rec.figures.unmatched) == (D(24), D(22), D(2))
    assert rec.outcome == "unbilled_usage"
    case = DiscrepancyCase.objects.get()  # a case for quantity 2 (gate G05-12)
    assert (case.quantity, case.cause) == (D(2), "unknown")


# --- REC-04 -----------------------------------------------------------------------------------


def test_rec04_boundary_lines_and_an_eight_day_period(
    period_world: CountWorld, frozen_clock: Clock
) -> None:
    w = period_world
    first = opening(w, frozen_clock, "29", on=(9, 24))
    count = closing(w, frozen_clock, "22", on=(10, 2))
    # Six lines dated 25 September to 1 October.
    inside = [w.bill(local(9, dom), "1") for dom in (25, 26, 27, 28, 29)]
    inside.append(w.bill(local(10, 1), "1"))
    on_closing_day = w.bill(local(10, 2), "1")
    on_opening_day = w.bill(local(9, 24), "1")
    period = w.period(count)
    rec = periods.compute(period)
    assert not rec.is_complete
    assert {line.pk for line in rec.boundary_open} == {on_closing_day.pk, on_opening_day.pk}
    assert (
        code_of(
            lambda: periods.acknowledge(w.ctx(w.reviewer), key=uuid.uuid4(), period_id=period.pk)
        )
        is ErrorCode.RECONCILIATION_INCOMPLETE
    )

    def assign(line: BillLine, count: Count, side: str) -> object:
        return periods.assign_boundary(
            w.ctx(w.reviewer), key=uuid.uuid4(), bill_line_id=line.pk, count_id=count.pk, side=side
        )

    assign(on_closing_day, count, "before")  # 2 October: this period
    assert not periods.compute(period).is_complete
    assign(on_opening_day, first, "before")  # 24 September: the period before (none here)
    rec = periods.compute(period)
    assert rec.is_complete
    assert (rec.figures.billed, rec.figures.usage, rec.figures.unmatched) == (D(7), D(7), D(0))
    assert rec.outcome == "agree"
    # A line is assigned once; a line not dated on the count day is no boundary line.
    assert code_of(lambda: assign(on_closing_day, count, "after")) is ErrorCode.BILL_LINE_ASSIGNED
    assert code_of(lambda: assign(inside[0], count, "before")) is ErrorCode.INVALID_VALUE


def test_reversing_an_assigned_bill_is_refused(
    period_world: CountWorld, frozen_clock: Clock
) -> None:
    w = period_world
    opening(w, frozen_clock, "10")
    count = closing(w, frozen_clock, "8")
    line = w.bill(local(10, 8), "2")  # dated on the closing count's day
    periods.assign_boundary(
        w.ctx(w.reviewer), key=uuid.uuid4(), bill_line_id=line.pk, count_id=count.pk, side="before"
    )
    bill_document = line.bill.document_id
    refused = lambda: reverse_document(  # noqa: E731
        w.issue.stock.ctx(), key=uuid.uuid4(), document_id=bill_document, reason="SYN"
    )
    assert code_of(refused) is ErrorCode.DEPENDENT_POSTINGS
    assert not PostedDocument.objects.filter(reversal_of_id=bill_document).exists()


# --- REC-05 -----------------------------------------------------------------------------------


def test_rec05_returns_and_expiry_stay_out_of_usage(
    period_world: CountWorld, frozen_clock: Clock
) -> None:
    w = period_world
    opening(w, frozen_clock, "40")
    frozen_clock.current = day(10, 2)
    w.receive(w.batch_a, "10")
    w.receive(w.batch_a, "-5", kind="return")  # a supplier return dispatched (S02 reference)
    draft = adjustments.prepare(
        w.ctx(w.reviewer).authority,
        reason="expiry_disposal",
        batch=w.batch_a,
        location=w.pharmacy,
        quantity="3",
        evidence="SYN expired",
    )
    adjustments.post(
        w.ctx(w.second_reviewer), key=uuid.uuid4(), draft_id=draft.pk, version=draft.version
    )
    bills(w, frozen_clock, "6", "6")
    count = closing(w, frozen_clock, "30")
    rec = periods.compute(w.period(count))
    f = rec.figures
    assert (f.opening, f.receipts, f.returns, f.adjustments, f.closing) == (
        D(40),
        D(10),
        D(5),
        D(3),
        D(30),
    )
    assert (f.usage, f.billed, f.unmatched) == (D(12), D(12), D(0))
    assert rec.outcome == "agree"


def test_rec05_an_unposted_draft_makes_the_period_incomplete(
    period_world: CountWorld, frozen_clock: Clock
) -> None:
    w = period_world
    opening(w, frozen_clock, "40")
    frozen_clock.current = day(10, 2)
    adjustments.prepare(
        w.ctx(w.reviewer).authority,
        reason="expiry_disposal",
        batch=w.batch_a,
        location=w.pharmacy,
        quantity="3",
        evidence="SYN expired, not yet posted",
    )
    w.issue.draft("2")  # an issue started and never posted
    count = closing(w, frozen_clock, "40")
    rec = periods.compute(w.period(count))
    assert len(rec.incomplete) == 2
    assert rec.state == "incomplete"
    assert rec.outcome_label == "Incomplete"


# --- REC-06 -----------------------------------------------------------------------------------


def test_rec06_a_missing_medicine_line_is_excluded(
    period_world: CountWorld, frozen_clock: Clock
) -> None:
    w = period_world
    opening(w, frozen_clock, "30")
    bills(w, frozen_clock, "1", "1", "1", "1", "1")
    w.bill(local(10, 7), "1", bill_type="missing_medicine")
    count = closing(w, frozen_clock, "25")
    rec = periods.compute(w.period(count))
    assert (rec.figures.usage, rec.figures.billed, rec.figures.unmatched) == (D(5), D(5), D(0))
    assert rec.outcome == "agree"


def test_a_missing_medicine_line_is_excluded_from_the_next_period_too(
    period_world: CountWorld, frozen_clock: Clock
) -> None:
    """A missing-medicine bill written after the closing count, about the earlier shortage, is
    dated in the next period and still never counts as a usage bill there (D05-23)."""
    w = period_world
    opening(w, frozen_clock, "30")
    bills(w, frozen_clock, "1", "1")
    first = closing(w, frozen_clock, "26")  # two unbilled
    assert periods.compute(w.period(first)).figures.unmatched == D(2)
    frozen_clock.current = day(10, 10, 20)
    w.bill(local(10, 10), "2", bill_type="missing_medicine")
    second = closing(w, frozen_clock, "26", on=(10, 15))
    rec = periods.compute(w.period(second))
    assert (rec.figures.usage, rec.figures.billed, rec.figures.unmatched) == (D(0), D(0), D(0))
    assert rec.outcome == "agree"


# --- REC-07 -----------------------------------------------------------------------------------


def test_rec07_bills_exceed_implied_usage(period_world: CountWorld, frozen_clock: Clock) -> None:
    w = period_world
    opening(w, frozen_clock, "10")
    bills(w, frozen_clock, "2", "3")
    count = closing(w, frozen_clock, "6")
    rec = periods.compute(w.period(count))
    assert (rec.figures.usage, rec.figures.billed, rec.figures.unmatched) == (D(4), D(5), D(-1))
    assert rec.outcome == "bills_exceed"
    case = DiscrepancyCase.objects.get()  # a case opens (gate G05-12)
    assert (case.outcome, case.quantity) == ("bills_exceed", D(-1))
    outcome = usage(w, count)
    assert outcome.result["usage"] == "4"  # type: ignore[attr-defined]
    rows = StockMovement.objects.filter(kind="adjustment")
    assert [(m.reason, m.delta) for m in rows] == [("count_derived_usage", D(-4))]
    assert not rows.filter(delta__gt=0).exists()  # no positive adjustment


# --- the period itself ------------------------------------------------------------------------


def test_the_first_count_opens_no_period_and_the_next_opens_from_it(
    period_world: CountWorld, frozen_clock: Clock
) -> None:
    w = period_world
    first = opening(w, frozen_clock, "10")
    assert not ReconciliationPeriod.objects.exists()
    count = closing(w, frozen_clock, "10")
    period = w.period(count)
    assert (period.opening_count_id, period.mode) == (first.pk, "count_derived")


def test_the_period_opens_from_the_observed_count_not_the_book(
    period_world: CountWorld, frozen_clock: Clock
) -> None:
    w = period_world
    opening(w, frozen_clock, "10")
    second = closing(w, frozen_clock, "8")  # 2 never adjusted
    third = closing(w, frozen_clock, "8", on=(10, 15))
    f = periods.compute(w.period(third)).figures
    assert (f.opening, f.closing, f.closing_book, f.usage) == (D(8), D(8), D(10), D(0))
    assert w.period(third).opening_count_id == second.pk
    # The earlier count is superseded; its difference is no longer applied on its own.
    assert code_of(lambda: w.apply(second)) is ErrorCode.INVALID_VALUE


def test_an_uncounted_batch_and_a_stale_count_are_incomplete(
    period_world: CountWorld, frozen_clock: Clock
) -> None:
    w = period_world
    opening(w, frozen_clock, "10")
    frozen_clock.current = day(10, 2)
    w.receive(w.batch_b, "4")
    count = closing(w, frozen_clock, "10")  # batch B is left uncounted
    rec = periods.compute(w.period(count))
    assert rec.incomplete == ["1 batch line(s) of the closing count uncounted"]
    w.receive(w.batch_a, "1", occurred_at=day(10, 7))  # entered late, happened before the count
    assert any("stale" in reason for reason in periods.compute(w.period(count)).incomplete)
    assert code_of(lambda: usage(w, count)) in (
        ErrorCode.COUNT_STALE,
        ErrorCode.RECONCILIATION_INCOMPLETE,
    )


def test_acknowledging_holds_the_bills_and_a_late_bill_makes_it_stale(
    period_world: CountWorld, frozen_clock: Clock
) -> None:
    w = period_world
    opening(w, frozen_clock, "29")
    (line,) = bills(w, frozen_clock, "9")
    count = closing(w, frozen_clock, "20")
    period = w.period(count)
    outcome = periods.acknowledge(w.ctx(w.reviewer), key=uuid.uuid4(), period_id=period.pk)
    assert PostedDocument.objects.get(pk=outcome.document_id).number.startswith("RCN-")
    assert periods.compute(period).state == "acknowledged"
    refused = lambda: reverse_document(  # noqa: E731
        w.issue.stock.ctx(), key=uuid.uuid4(), document_id=line.bill.document_id, reason="SYN"
    )
    assert code_of(refused) is ErrorCode.DEPENDENT_POSTINGS
    assert (
        code_of(
            lambda: periods.acknowledge(w.ctx(w.reviewer), key=uuid.uuid4(), period_id=period.pk)
        )
        is ErrorCode.INVALID_VALUE
    )
    frozen_clock.advance(hours=1)
    w.bill(local(10, 5), "1")  # recorded after the review, dated inside the period
    assert periods.compute(period).state == "stale"
    # Reopening the review is a reversal of its document; the bill can then be reversed.
    reverse_document(
        w.ctx(w.reviewer), key=uuid.uuid4(), document_id=outcome.document_id, reason="SYN reopen"
    )
    assert periods.compute(period).state == "review"


def test_count_derived_usage_needs_a_second_person(
    period_world: CountWorld, frozen_clock: Clock
) -> None:
    w = period_world
    opening(w, frozen_clock, "10", on=(10, 1))
    bills(w, frozen_clock, "2")
    frozen_clock.current = day(10, 8)
    count = w.count({w.batch_a: "8"}, user=w.reviewer)
    # Changed expectation (kernel follow-up, G05-24): INVALID_VALUE before.
    assert code_of(lambda: usage(w, count, user=w.reviewer)) is ErrorCode.SEPARATION_REQUIRED
    usage(w, count, user=w.second_reviewer)
    assert code_of(lambda: usage(w, count, user=w.second_reviewer)) is ErrorCode.VERSION_CONFLICT
    # Count-derived periods are not corrected as plain count corrections.
    assert on_hand(w.batch_a, w.pharmacy) == D(8)


def test_a_count_derived_period_refuses_a_plain_correction(
    period_world: CountWorld, frozen_clock: Clock
) -> None:
    w = period_world
    opening(w, frozen_clock, "10")
    count = closing(w, frozen_clock, "8")
    assert code_of(lambda: w.apply(count)) is ErrorCode.INVALID_VALUE


def test_setting_aside_a_stale_count(period_world: CountWorld, frozen_clock: Clock) -> None:
    w = period_world
    first = opening(w, frozen_clock, "10")
    stale = closing(w, frozen_clock, "9")
    w.receive(w.batch_a, "1", occurred_at=day(10, 7))
    authority = w.ctx(w.reviewer).authority
    assert code_of(lambda: periods.set_aside(authority, first.pk, reason="SYN")) is (
        ErrorCode.INVALID_VALUE
    )  # only the latest count
    periods.set_aside(authority, stale.pk, reason="SYN late receipt entered")
    assert periods.compute(w.period(stale)).state == "set_aside"
    recount = closing(w, frozen_clock, "11", on=(10, 9))
    assert w.period(recount).opening_count_id == first.pk
    f = periods.compute(w.period(recount)).figures
    assert (f.opening, f.receipts, f.closing, f.usage) == (D(10), D(1), D(11), D(0))
