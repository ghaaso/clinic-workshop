"""Regression tests for the root's S05 gate review round 1 (G05-01 to G05-21, recorded on the wave
board under "S05 gate review"): each failed, or could not be written, before its fix."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import date
from decimal import Decimal

import pytest

from clinic.identity.models import User
from clinic.identity.permissions import Authority
from clinic.identity.testing import Clock
from clinic.inventory import ledger
from clinic.inventory.models import Location, StockMovement
from clinic.issuing import issues, pending, references
from clinic.issuing.models import IssueDraft
from clinic.operations.models import PostedDocument
from clinic.operations.periods import close_period
from clinic.operations.reversal import reverse_document
from clinic.operations.testing import context_for
from clinic.purchasing import orders, posting, receiving
from clinic.reconciliation import adjustments, counts, modes, periods
from clinic.reconciliation.models import AdjustmentDraft, BoundaryAssignment
from clinic.reconciliation.testing import CountWorld, day, local, make_person
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db

D = Decimal


def code_of(call: Callable[[], object]) -> ErrorCode:
    with pytest.raises(ClinicError) as raised:
        call()
    return raised.value.code


def _prepare(w: CountWorld, quantity: str) -> AdjustmentDraft:
    return adjustments.prepare(
        w.ctx(w.reviewer).authority,
        reason="expiry_disposal",
        batch=w.batch_a,
        location=w.pharmacy,
        quantity=quantity,
        evidence="SYN expiry check sheet",
    )


def _post(w: CountWorld, draft: AdjustmentDraft) -> object:
    return adjustments.post(
        w.ctx(w.second_reviewer), key=uuid.uuid4(), draft_id=draft.pk, version=draft.version
    )


# --- G05-01: drafts made before a count -------------------------------------------------------


def test_g01_a_disposal_drafted_before_the_count_is_never_removed_twice(
    count_world: CountWorld, frozen_clock: Clock
) -> None:
    """Book 20; three expired units are taken off the shelf and drafted; the count sees 17. The
    count's -3 is not applied while the draft is open, and posting the draft (the removal it
    records) makes the count stale, so the book ends at 17, never 14."""
    w = count_world
    w.receive(w.batch_a, "20")
    draft = _prepare(w, "3")
    frozen_clock.advance(minutes=5)
    count = w.count({w.batch_a: "17"})  # a first count: no period
    refused = code_of(lambda: w.apply(count, user=w.second_reviewer))
    assert refused is ErrorCode.RECONCILIATION_INCOMPLETE
    assert ledger.on_hand(w.batch_a, w.pharmacy) == D(20)
    frozen_clock.advance(minutes=5)
    outcome = _post(w, draft)
    document = PostedDocument.objects.get(pk=outcome.document_id)  # type: ignore[attr-defined]
    assert document.occurred_at == draft.created_at  # the event time is the draft's
    assert ledger.on_hand(w.batch_a, w.pharmacy) == D(17)
    assert counts.is_stale(count)
    assert code_of(lambda: w.apply(count, user=w.second_reviewer)) is ErrorCode.COUNT_STALE
    assert ledger.on_hand(w.batch_a, w.pharmacy) == D(17)


def test_g01_a_draft_made_after_the_observation_does_not_hold_the_count_back(
    count_world: CountWorld, frozen_clock: Clock
) -> None:
    w = count_world
    w.receive(w.batch_a, "20")
    count = w.count({w.batch_a: "18"})
    frozen_clock.advance(minutes=5)
    _prepare(w, "1")
    w.apply(count, user=w.second_reviewer)
    assert ledger.on_hand(w.batch_a, w.pharmacy) == D(18)


def test_g01_an_unposted_draft_holds_back_count_derived_usage(
    period_world: CountWorld, frozen_clock: Clock
) -> None:
    w = period_world
    frozen_clock.current = day(10, 1)
    w.receive(w.batch_a, "10")
    w.count({w.batch_a: "10"})
    frozen_clock.current = day(10, 4)
    w.issue.draft("2")  # handed over, never posted
    frozen_clock.current = day(10, 8)
    closing = w.count({w.batch_a: "8"})
    refused = code_of(
        lambda: periods.post_usage(
            w.ctx(w.reviewer), key=uuid.uuid4(), period_id=w.period(closing).pk
        )
    )
    assert refused is ErrorCode.RECONCILIATION_INCOMPLETE
    assert ledger.on_hand(w.batch_a, w.pharmacy) == D(10)


# --- G05-03: count-day lines captured at an issue ---------------------------------------------


def test_g03_a_count_day_line_captured_at_an_issue_takes_its_side_from_the_cutoff(
    period_world: CountWorld, frozen_clock: Clock
) -> None:
    w = period_world
    w.set_mode("full_capture")
    frozen_clock.current = day(10, 1)
    w.receive(w.batch_a, "10")
    w.count({w.batch_a: "10"})
    frozen_clock.current = day(10, 8, 8)
    w.issue.issue("1", book="SYN-BOOK-C", number="SYN-C1")  # before the count, same day
    frozen_clock.current = day(10, 8, 9)
    closing = w.count({w.batch_a: "9"})
    frozen_clock.current = day(10, 8, 10)
    later = w.issue.issue("2", book="SYN-BOOK-C", number="SYN-C2")  # after it, same day
    rec = periods.compute(w.period(closing))
    assert not rec.boundary_open, "no assignment is asked for"
    assert [line.quantity for line in rec.bill_lines] == [D(1)]
    assert (rec.figures.usage, rec.figures.billed, rec.outcome) == (D(1), D(1), "agree")
    line = rec.bill_lines[0]
    refused = code_of(
        lambda: periods.assign_boundary(
            w.ctx(w.reviewer),
            key=uuid.uuid4(),
            bill_line_id=line.pk,
            count_id=closing.pk,
            side="after",
        )
    )
    assert refused is ErrorCode.INVALID_VALUE
    # No assignment document froze the later issue: it is reversed normally.
    document = later.document_id
    reverse_document(w.issue.stock.ctx(), key=uuid.uuid4(), document_id=document, reason="SYN")
    assert PostedDocument.objects.filter(reversal_of_id=document).exists()


# --- G05-04: pending issues released by the issue's own mode ----------------------------------


def test_g04_a_count_derived_issue_in_a_full_capture_items_period_leaves_the_queue(
    period_world: CountWorld, frozen_clock: Clock
) -> None:
    """A full-capture period holding an issue posted count-derived: S04 refuses to link it;
    acknowledging the period releases it, because the issue's own ``posted_mode`` decides.

    Changed expectation (posting follow-ups, G05-23, D04-32; root gate PQ-01): S04 asked only
    the clinic default before, so setting the item to full capture still gave a count-derived
    issue. S04 now posts under the mode of the medicine's current period, so the issue comes
    from a set-aside count instead: counted full capture, the item back to the count-derived
    default, counted again (a count-derived period), the issue posted there, that count set
    aside; the next count closes the full-capture period that now holds the issue."""
    w = period_world
    authority = w.issue.stock.ctx().authority
    modes.set_item_mode(authority, w.item.pk, mode="full_capture", level="", expected_mode="",
                        expected_level="")  # fmt: skip
    frozen_clock.current = day(10, 1)
    w.receive(w.batch_a, "10")
    w.count({w.batch_a: "10"})
    modes.set_item_mode(authority, w.item.pk, mode="", level="", expected_mode="full_capture",
                        expected_level="")  # fmt: skip
    frozen_clock.current = day(10, 2)
    later = w.count({w.batch_a: "10"})
    assert later.mode == "count_derived"
    frozen_clock.current = day(10, 3)
    w.issue.issue("1")  # pending, "bill to be written later"
    issue = IssueDraft.objects.get(status="posted")
    assert issue.posted_mode == "count_derived"
    periods.set_aside(w.ctx(w.reviewer).authority, later.pk, reason="SYN")
    assert issues.posting_mode(w.item) == "full_capture"
    frozen_clock.current = day(10, 8)
    closing = w.count({w.batch_a: "9"})
    period = w.period(closing)
    assert period.mode == "full_capture"
    assert issue in pending.pending_issues()
    assert not references.bill_expected_for(issue)
    periods.acknowledge(w.ctx(w.reviewer), key=uuid.uuid4(), period_id=period.pk)
    assert issue not in pending.pending_issues()


# --- G05-11: set aside under the scope locks --------------------------------------------------


def test_g11_a_count_is_not_set_aside_while_another_count_is_open(
    count_world: CountWorld, frozen_clock: Clock
) -> None:
    w = count_world
    w.receive(w.batch_a, "10")
    first = w.count({w.batch_a: "9"})
    frozen_clock.advance(minutes=5)
    w.start()
    refused = code_of(
        lambda: periods.set_aside(w.ctx(w.reviewer).authority, first.pk, reason="SYN")
    )
    assert refused is ErrorCode.COUNT_IN_PROGRESS


# --- G05-12: closed periods for the two posting commands without that test --------------------


def test_g12_apply_and_boundary_assignment_refuse_a_closed_date(
    period_world: CountWorld, frozen_clock: Clock
) -> None:
    w = period_world
    w.set_mode("full_capture")
    frozen_clock.current = day(10, 1)
    w.receive(w.batch_a, "20")
    w.count({w.batch_a: "20"})
    frozen_clock.current = day(10, 8)
    count = w.count({w.batch_a: "17"})
    frozen_clock.current = day(10, 8, 20)
    line = w.bill(local(10, 8), "1")
    frozen_clock.current = day(10, 9)
    close_period(w.issue.stock.ctx().authority, through=date(2026, 10, 8), reason="SYN close")
    frozen_clock.current = day(10, 8, 21)
    assert code_of(lambda: w.apply(count)) is ErrorCode.PERIOD_CLOSED
    assign = lambda: periods.assign_boundary(  # noqa: E731
        w.ctx(w.reviewer), key=uuid.uuid4(), bill_line_id=line.pk, count_id=count.pk, side="before"
    )
    assert code_of(assign) is ErrorCode.PERIOD_CLOSED
    assert not StockMovement.objects.filter(kind="adjustment").exists()
    assert not BoundaryAssignment.objects.exists()


def test_g12_rec05_a_return_posted_as_an_issue_is_rejected(
    count_world: CountWorld,
) -> None:
    w = count_world
    w.receive(w.batch_a, "10")
    draft = w.issue.draft("2")
    refused = code_of(lambda: w.issue.post(draft, purpose="supplier_return"))
    assert refused is ErrorCode.INVALID_VALUE
    assert not StockMovement.objects.filter(kind="issue").exists()


# --- G05-14: a location the opening count did not cover ---------------------------------------


def test_g14_a_reactivated_locations_history_stays_out_of_the_period(
    period_world: CountWorld, frozen_clock: Clock
) -> None:
    w = period_world
    frozen_clock.current = day(9, 20)
    w.receive(w.batch_b, "5", w.hold)  # stock held, then the location is closed
    Location.objects.filter(pk=w.hold.pk).update(is_active=False)
    frozen_clock.current = day(10, 1)
    w.receive(w.batch_a, "10")
    w.count({w.batch_a: "10"})
    Location.objects.filter(pk=w.hold.pk).update(is_active=True)
    frozen_clock.current = day(10, 8)
    closing = w.start()
    w.observe(closing, w.batch_a, "10")
    w.observe(closing, w.batch_b, "5", location=w.hold)
    w.save(closing)
    closing.refresh_from_db()
    rec = periods.compute(w.period(closing))
    assert rec.figures.receipts == D(0), "the September receipt is not a period receipt"
    assert any("not in the opening count" in reason for reason in rec.incomplete)


# --- G05-19: the closing count's makers do not acknowledge it ---------------------------------


def test_g19_whoever_counted_does_not_acknowledge_the_period(
    period_world: CountWorld, frozen_clock: Clock
) -> None:
    w = period_world
    frozen_clock.current = day(10, 1)
    w.receive(w.batch_a, "10")
    w.count({w.batch_a: "10"})
    frozen_clock.current = day(10, 8)
    closing = w.count({w.batch_a: "10"}, user=w.reviewer)
    period = w.period(closing)
    refused = code_of(
        lambda: periods.acknowledge(w.ctx(w.reviewer), key=uuid.uuid4(), period_id=period.pk)
    )
    # Changed expectation (kernel follow-up, G05-24): INVALID_VALUE before.
    assert refused is ErrorCode.SEPARATION_REQUIRED
    periods.acknowledge(w.ctx(w.second_reviewer), key=uuid.uuid4(), period_id=period.pk)
    assert periods.compute(period).state == "acknowledged"


# --- G05-01, gate round 2: drafts posted after the count with their own event time ------------


def test_g01_r2_an_issue_drafted_before_the_count_and_posted_after_it_makes_the_count_stale(
    count_world: CountWorld, frozen_clock: Clock
) -> None:
    """Book 20; 10:00 an issue draft of 3 (the medicine handed over); 10:05 the count sees 17;
    10:10 the issue is posted at its default time (after the observation). The count is stale,
    so its -3 is never applied on top: the book ends at 17, not 14."""
    w = count_world
    w.receive(w.batch_a, "20")
    draft = w.issue.draft("3", batch=w.batch_a, reason="SYN shelf order")
    frozen_clock.advance(minutes=5)
    count = w.count({w.batch_a: "17"})
    assert code_of(lambda: w.apply(count)) is ErrorCode.RECONCILIATION_INCOMPLETE
    frozen_clock.advance(minutes=5)
    draft.refresh_from_db()
    outcome = w.issue.post(draft)
    document = PostedDocument.objects.get(pk=outcome.document_id)
    assert count.observed_at is not None
    assert document.occurred_at > count.observed_at  # S04's event time is the posting time
    assert ledger.on_hand(w.batch_a, w.pharmacy) == D(17)
    assert counts.is_stale(count)
    assert [row.why for row in counts.later_movements(count)] == ["drafted before the count"]
    frozen_clock.advance(minutes=5)
    assert code_of(lambda: w.apply(count)) is ErrorCode.COUNT_STALE
    assert ledger.on_hand(w.batch_a, w.pharmacy) == D(17)


def test_g01_r2_a_delivery_check_made_before_the_count_and_saved_after_it_is_not_added_twice(
    count_world: CountWorld, frozen_clock: Clock
) -> None:
    """Book 10; 10:00 five units of the same lot arrive and the check is started (the goods go on
    the shelf); 10:05 the count sees 15; 10:10 the check is saved (its event time), 10:15 it is
    verified and posted. The count is stale, so its +5 is never applied: the book ends at 15."""
    w = count_world
    w.receive(w.batch_a, "10")
    receiver = make_person("syn-receiver", ["receipt.create", "supplier.read"], w.now)
    verifier = make_person("syn-verifier", ["receipt.verify", "supplier.read"], w.now)
    buyer = make_person("syn-buyer", ["purchase.request", "supplier.read"], w.now)

    def as_(user: User) -> Authority:
        return context_for(user).authority

    supplier = orders.create_supplier(as_(buyer), name="SYN Supplier A")
    check = receiving.start(
        as_(receiver),
        supplier=supplier,
        delivery_date=frozen_clock.now().date(),
        delivery_reference="SYN-DN-1",
        purchase_order=None,
    )
    line = receiving.add_line(as_(receiver), check.pk, check.version, item=w.item, conversion=None)
    check.refresh_from_db()
    receiving.set_quantities(
        as_(receiver), check.pk, check.version, line_id=line.pk, offered="5", accepted="5",
        rejected="0", rejected_reason="",
    )  # fmt: skip
    check.refresh_from_db()
    receiving.set_batch(
        as_(receiver), check.pk, check.version, line_id=line.pk, lot="SYN-A",
        expiry_date=date(2027, 6, 30), expiry_precision="day", rejected_custody="",
    )  # fmt: skip
    frozen_clock.advance(minutes=5)
    count = w.count({w.batch_a: "15"})
    assert code_of(lambda: w.apply(count)) is ErrorCode.RECONCILIATION_INCOMPLETE
    frozen_clock.advance(minutes=5)
    check.refresh_from_db()
    receiving.submit(as_(receiver), check.pk, check.version)
    assert code_of(lambda: w.apply(count)) is ErrorCode.RECONCILIATION_INCOMPLETE
    frozen_clock.advance(minutes=5)
    check.refresh_from_db()
    posting.verify_and_post(
        context_for(verifier), key=uuid.uuid4(), check_id=check.pk, version=check.version
    )
    assert ledger.on_hand(w.batch_a, w.pharmacy) == D(15)
    assert counts.is_stale(count)
    assert code_of(lambda: w.apply(count)) is ErrorCode.COUNT_STALE
    assert ledger.on_hand(w.batch_a, w.pharmacy) == D(15)


def test_g01_r2_count_derived_usage_after_the_drafted_issue_is_posted_is_refused(
    period_world: CountWorld, frozen_clock: Clock
) -> None:
    w = period_world
    frozen_clock.current = day(10, 1)
    w.receive(w.batch_a, "10")
    w.count({w.batch_a: "10"})
    frozen_clock.current = day(10, 4)
    draft = w.issue.draft("2")  # handed over
    frozen_clock.current = day(10, 8)
    closing = w.count({w.batch_a: "8"})
    period = w.period(closing)

    def usage() -> object:
        return periods.post_usage(w.ctx(w.reviewer), key=uuid.uuid4(), period_id=period.pk)

    assert code_of(usage) is ErrorCode.RECONCILIATION_INCOMPLETE
    frozen_clock.current = day(10, 9)
    draft.refresh_from_db()
    w.issue.post(draft)  # its event time is 9 October, after the closing count
    assert ledger.on_hand(w.batch_a, w.pharmacy) == D(8)
    assert counts.is_stale(closing)
    assert code_of(usage) in {ErrorCode.COUNT_STALE, ErrorCode.RECONCILIATION_INCOMPLETE}
    assert ledger.on_hand(w.batch_a, w.pharmacy) == D(8)
    assert not StockMovement.objects.filter(kind="adjustment").exists()


def test_g01_r2_a_draft_dated_before_the_count_but_made_after_it_holds_the_count_back(
    count_world: CountWorld, frozen_clock: Clock
) -> None:
    """10:00 three units handed over, nothing written; 10:05 the count sees 17; 10:10 the issue
    is drafted with 10:00 as its time. Applying waits for it; once posted, its event time makes
    the count stale."""
    w = count_world
    w.receive(w.batch_a, "20")
    handed_over = frozen_clock.now()
    frozen_clock.advance(minutes=5)
    count = w.count({w.batch_a: "17"})
    frozen_clock.advance(minutes=5)
    draft = w.issue.draft("3", batch=w.batch_a, reason="SYN shelf order")
    draft = issues.save_reference(
        w.issue.ctx().authority,
        draft.pk,
        draft.version,
        purpose="dispense",
        pending_reason="bill_later",
        occurred_at=handed_over,
    )
    assert code_of(lambda: w.apply(count)) is ErrorCode.RECONCILIATION_INCOMPLETE
    assert ledger.on_hand(w.batch_a, w.pharmacy) == D(20)
    issues.post(
        w.issue.ctx(),
        key=draft.post_key,
        draft_id=draft.pk,
        version=draft.version,
        purpose="dispense",
        pending_reason="bill_later",
        occurred_at=handed_over,
    )
    assert counts.is_stale(count)
    assert code_of(lambda: w.apply(count)) is ErrorCode.COUNT_STALE
    assert ledger.on_hand(w.batch_a, w.pharmacy) == D(17)
