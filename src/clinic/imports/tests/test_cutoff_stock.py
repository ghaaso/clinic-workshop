"""Stock opening cutoff guards (wave board G10-20; D10-40, D04-31, D03-24, D05-32).

A stock opening is the medicine's shelf at the end of its cutoff day, as for cash and pay (root
gate round 1, GC-01): the import posts only once that day has ended (here 3 November 2026 09:00
UTC; cutoff date 2 November; the test zone is UTC), and its opening count is recorded as
observed at the last instant of 2 November. A later stock posting whose event is at or before
that observation, whose draft was made at or before it, or whose posting or source date is on or
before the cutoff is refused: the opening already counts it, and S05 would otherwise make the
opening count stale. What happened after the cutoff day but before the import posted is entered
afterwards with its own time. Every medicine, person and quantity is synthetic.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from django.db import IntegrityError

from clinic.identity.models import User
from clinic.identity.permissions import Authority
from clinic.imports import openings
from clinic.imports.models import StockOpening
from clinic.imports.testing import CUTOFF, ImportWorld, build_import_world, make_person, stock_row
from clinic.inventory.ledger import on_hand
from clinic.inventory.models import Batch, StockLayer, StockMovement
from clinic.issuing import issues
from clinic.issuing.models import IssueDraft
from clinic.operations.cutoffs import end_of_day
from clinic.operations.reversal import reverse_document
from clinic.operations.testing import Line, context_for, post_reference, random_tag
from clinic.purchasing import posting as receipt_posting
from clinic.purchasing import returns
from clinic.purchasing.testing import LineSpec, saved_check
from clinic.reconciliation import adjustments, counts, modes, periods
from clinic.reconciliation.models import CountSetAside
from clinic.shared.errors import ClinicError

pytestmark = pytest.mark.django_db

DAY_AFTER = date(2026, 11, 3)
HOLD = "This medicine is in a stock import that is submitted or approved and not yet posted"
# The opening count's observation: the last instant of the cutoff day.
OBSERVED = datetime(2026, 11, 2, 23, 59, 59, 999999, tzinfo=UTC)
# On the cutoff day, after the paper count (17:00): still inside the opening.
EVENING = datetime(2026, 11, 2, 19, 0, tzinfo=UTC)
# The day after, before the import posts at 09:00: not in the opening.
MORNING_AFTER = datetime(2026, 11, 3, 8, 0, tzinfo=UTC)
CONTROL = {"rows": 1, "value_minor": 1000, "unknown_cost_rows": 0}

STOCK_PEOPLE = [
    "catalogue.read", "stock.read", "issue.create", "issue.post", "stock.adjust",
    "stock.reverse", "receipt.create", "receipt.verify", "supplier.read",
    "count.capture", "audit.read", "reconciliation.review",
]  # fmt: skip


@pytest.fixture
def w(import_world: ImportWorld) -> ImportWorld:
    return import_world


def person(w: ImportWorld, name: str) -> User:
    """Granted on the cutoff day, so a draft can be entered before the opening and that day."""
    return make_person(
        f"syn-{name}-{random_tag()}", STOCK_PEOPLE, datetime(2026, 11, 2, 9, tzinfo=UTC)
    )


def authority(user: User, at: datetime) -> Authority:
    return Authority(user, mfa_verified=True, at=at)


def w_ctx(user: User, at: datetime) -> Any:
    return context_for(user, at)


def open_stock(w: ImportWorld, quantity: str = "10") -> StockOpening:
    """Ten tablets of SYN Amoxa 500 at 1.00 each, posted at ``w.at``."""
    w.run(
        "stock",
        [stock_row("SYN-S1", quantity, code=w.amoxil_500.sku, cost="1.00")],
        {
            "rows": 1,
            "value_minor": int(Decimal(quantity) * 100),
            "unknown_cost_rows": 0,
            "quantities": {w.amoxil_500.sku: quantity},
        },
    )
    return StockOpening.objects.select_related("count").get(item=w.amoxil_500)


def issue(w: ImportWorld, who: User, *, drafted: datetime, posted: datetime, **post: Any) -> Any:
    draft = issues.start(authority(who, drafted), item=w.amoxil_500, conversion=None, quantity="2")
    return issues.post(
        w_ctx(who, posted), key=uuid.uuid4(), draft_id=draft.pk, version=draft.version,
        purpose="dispense", pending_reason="bill_later", **post,
    )  # fmt: skip


def refused(error: pytest.ExceptionInfo[ClinicError]) -> str:
    assert "This medicine's opening stock" in error.value.message
    return next(iter(error.value.field_errors.values()))[0]


def test_the_opening_count_observes_the_end_of_the_cutoff_day(w: ImportWorld) -> None:
    opening = open_stock(w)
    assert end_of_day(CUTOFF) == OBSERVED
    assert opening.count.observed_at == OBSERVED
    assert opening.cutoff_date == CUTOFF


def test_a_stock_opening_is_not_approved_or_posted_on_its_cutoff_day() -> None:
    """GC-01: posted on the cutoff day, a delivery entered later that day and dated that day
    would be counted again; approved on it, the control sheet would vouch for a shelf whose day
    has not ended (round 2, RR-3). Both wait until the day has ended. The posting refusal is
    reached here only with the clock set back after the approval: defence in depth."""
    w = build_import_world(datetime(2026, 11, 2, 12, tzinfo=UTC))
    batch = w.stage("stock", [stock_row("SYN-S1", "10", code=w.amoxil_500.sku, cost="1.00")])
    w.validate(batch)
    w.submit(batch)
    control = CONTROL | {"quantities": {w.amoxil_500.sku: "10"}}
    with pytest.raises(ClinicError) as approved_same_day:
        w.approve(batch, control)
    assert "approve it once that day has ended" in approved_same_day.value.message
    batch.refresh_from_db()
    openings.approve(
        w.ctx(at=datetime(2026, 11, 3, 0, 0, tzinfo=UTC)), key=uuid.uuid4(), batch_id=batch.pk,
        version=batch.version, control=control,
    )  # fmt: skip
    batch.refresh_from_db()
    with pytest.raises(ClinicError) as same_day:
        openings.post(
            w.ctx(at=datetime(2026, 11, 2, 23, tzinfo=UTC)), key=uuid.uuid4(),
            batch_id=batch.pk, version=batch.version,
        )  # fmt: skip
    assert "post it once that day has ended" in same_day.value.message
    assert not StockOpening.objects.filter(item=w.amoxil_500).exists()
    batch.refresh_from_db()
    openings.post(
        w.ctx(at=datetime(2026, 11, 3, 0, 1, tzinfo=UTC)), key=uuid.uuid4(), batch_id=batch.pk,
        version=batch.version,
    )  # fmt: skip
    assert StockOpening.objects.get(item=w.amoxil_500).count.observed_at == OBSERVED


def test_an_issue_of_the_cutoff_day_is_refused_and_one_of_the_morning_after_posts(
    w: ImportWorld,
) -> None:
    open_stock(w)
    who = person(w, "issuer")
    later = w.at + timedelta(minutes=5)
    with pytest.raises(ClinicError) as evening:
        issue(w, who, drafted=later, posted=later, occurred_at=EVENING)
    assert refused(evening) == "Happened on or before the opening's cutoff day."
    with pytest.raises(ClinicError) as at_observation:
        issue(w, who, drafted=later, posted=later, occurred_at=OBSERVED)
    assert refused(at_observation) == "Happened on or before the opening's cutoff day."
    # After the cutoff day but before the import posted (open item 3, GC-04): entered after the
    # import with its own time, it posts, and the opening count stays fresh.
    issue(w, who, drafted=later, posted=later, occurred_at=MORNING_AFTER)
    issue(w, who, drafted=later, posted=later)
    count = StockOpening.objects.get(item=w.amoxil_500).count
    assert not counts.is_stale(count)


def test_an_issue_drafted_on_the_cutoff_day_is_refused_and_says_leave_it_out(
    w: ImportWorld,
) -> None:
    """Before the opening the draft is allowed (step 1 has no stock effect); posting a draft of
    the cutoff day after the opening would count it twice and make the count stale (S05,
    G05-01), so it is refused, and the refusal does not invite re-entering it (GC-02)."""
    who = person(w, "issuer")
    draft = issues.start(authority(who, EVENING), item=w.amoxil_500, conversion=None, quantity="2")
    morning = issues.start(
        authority(who, MORNING_AFTER), item=w.amoxil_500, conversion=None, quantity="2"
    )
    open_stock(w)
    later = w.at + timedelta(minutes=5)
    with pytest.raises(ClinicError) as drafted:
        issues.post(
            w_ctx(who, later), key=uuid.uuid4(), draft_id=draft.pk, version=draft.version,
            purpose="dispense", pending_reason="bill_later",
        )  # fmt: skip
    assert refused(drafted) == "Entered on or before the opening's cutoff day."
    advice = drafted.value.suggested_next_action
    assert advice.startswith("If it happened on or before 2026-11-02, leave it out")
    assert "Only if it happened after that day" in advice
    # Drafted the morning after, before the import posted: not in the opening.
    issues.post(
        w_ctx(who, later), key=uuid.uuid4(), draft_id=morning.pk, version=morning.version,
        purpose="dispense", pending_reason="bill_later", occurred_at=MORNING_AFTER,
    )  # fmt: skip
    assert not counts.is_stale(StockOpening.objects.get(item=w.amoxil_500).count)


def test_without_an_opening_a_backdated_issue_posts_as_before(w: ImportWorld) -> None:
    """No opening for SYN Amoxa 500: stock in through S02's reference poster, then an issue
    an hour in the past posts."""
    other = person(w, "issuer")
    post_reference(
        w_ctx(make_person("syn-poster-ref", ["receipt.post"], w.at), w.at), uuid.uuid4(),
        lines=[Line(_batch(w), w.pharmacy, "5")],
    )  # fmt: skip
    later = w.at + timedelta(minutes=5)
    issue(w, other, drafted=later, posted=later, occurred_at=w.at - timedelta(hours=1))


def _batch(w: ImportWorld) -> Batch:
    from clinic.inventory import services as inventory

    return inventory.register_batch(
        w.authority(w.setup), w.amoxil_500, lot="SYN-LOT-9", expiry_date=date(2027, 6, 30),
        expiry_precision="day",
    )  # fmt: skip


def test_a_receipt_dated_before_the_cutoff_or_checked_in_before_the_opening_is_refused(
    w: ImportWorld,
) -> None:
    from clinic.purchasing import orders

    open_stock(w)
    receiver, doctor = person(w, "receiver"), person(w, "doctor")
    later = w.at + timedelta(minutes=5)
    supplier = orders.create_supplier(authority(w.setup, w.at), name="SYN Supplier C")
    spec = LineSpec(pack=None, offered="4", accepted="4", rejected="0", lot="SYN-LOT-1",
                    expiry=date(2027, 6, 30))  # fmt: skip

    def check(on: date, at: datetime, reference: str) -> Any:
        return saved_check(
            authority(receiver, at), supplier, [(w.amoxil_500, spec)], reference=reference,
            delivery_date=on,
        )  # fmt: skip

    def verify(found: Any) -> Any:
        found.refresh_from_db()
        return receipt_posting.verify_and_post(
            w_ctx(doctor, later), key=uuid.uuid4(), check_id=found.pk, version=found.version
        )

    with pytest.raises(ClinicError) as dated:
        verify(check(date(2026, 11, 1), later, "SYN-DN-1"))
    assert refused(dated) == "Dated on or before the opening's cutoff."
    # The cutoff day is inside the opening (R1-2, GC-01). GC-01's sequence: a delivery
    # shelved that day, counted on paper, then checked in after the import.
    with pytest.raises(ClinicError) as on_cutoff:
        verify(check(CUTOFF, later, "SYN-DN-2"))
    assert refused(on_cutoff) == "Dated on or before the opening's cutoff."
    # Checked in on the cutoff day itself, before the import: the draft rule answers first.
    with pytest.raises(ClinicError) as checked_in:
        verify(check(CUTOFF, EVENING, "SYN-DN-4"))
    assert refused(checked_in) == "Entered on or before the opening's cutoff day."
    # Delivered and checked in the morning after, before the import posted: not in it.
    verify(check(DAY_AFTER, MORNING_AFTER, "SYN-DN-3"))
    assert StockMovement.objects.filter(document__doc_type="receipt").count() == 1


def test_a_return_posted_before_the_cutoff_is_refused(w: ImportWorld) -> None:
    from clinic.purchasing import orders

    open_stock(w)
    receiver, doctor = person(w, "receiver"), person(w, "doctor")
    later = w.at + timedelta(minutes=5)
    supplier = orders.create_supplier(authority(w.setup, w.at), name="SYN Supplier D")
    spec = LineSpec(pack=None, offered="4", accepted="4", rejected="0", lot="SYN-LOT-R",
                    expiry=date(2027, 9, 30))  # fmt: skip
    found = saved_check(
        authority(receiver, later), supplier, [(w.amoxil_500, spec)], reference="SYN-DN-R",
        delivery_date=DAY_AFTER,
    )  # fmt: skip
    found.refresh_from_db()
    receipt_posting.verify_and_post(
        w_ctx(doctor, later), key=uuid.uuid4(), check_id=found.pk, version=found.version
    )
    layer = StockLayer.objects.get(batch__lot="SYN-LOT-R")
    line = returns.ReturnLineInput(layer_id=layer.pk, quantity="1", evidence="SYN note")
    # A delivery of the cutoff day is refused at the receipt, and a return cannot be dated
    # before its delivery, so the return's own date rule is reached through its posting date:
    # before the cutoff and on it (GC-01).
    for on, reference in ((date(2026, 11, 1), "SYN-RN-1"), (CUTOFF, "SYN-RN-3")):
        with pytest.raises(ClinicError) as backdated:
            returns.dispatch_return(
                w_ctx(doctor, later), key=uuid.uuid4(), supplier_id=supplier.pk,
                dispatch_date=DAY_AFTER, reference=reference, reason="damaged", lines=[line],
                posting_date=on,
            )  # fmt: skip
        assert refused(backdated) == "Dated on or before the opening's cutoff."
    returns.dispatch_return(
        w_ctx(doctor, later), key=uuid.uuid4(), supplier_id=supplier.pk,
        dispatch_date=DAY_AFTER,
        reference="SYN-RN-2", reason="damaged", lines=[line],
    )  # fmt: skip


def test_an_adjustment_drafted_on_the_cutoff_day_is_refused(w: ImportWorld) -> None:
    """An adjustment's event is its time of entry (D05-32). Drafted at the observation, the
    last instant of the cutoff day, it is refused; drafted the morning after, it posts. An
    adjustment entered after the cutoff day for something that happened on it is not caught
    (GC-02: the person cannot state when it happened); that stays on the open list."""
    open_stock(w)
    maker, reviewer = person(w, "maker"), person(w, "reviewer")
    batch = Batch.objects.get(item=w.amoxil_500)
    draft = adjustments.prepare(
        authority(maker, OBSERVED), reason="damage_after_acceptance", batch=batch,
        location=w.pharmacy, quantity="1", evidence="SYN broken strip",
    )  # fmt: skip
    later = w.at + timedelta(minutes=5)
    with pytest.raises(ClinicError) as drafted:
        adjustments.post(w_ctx(reviewer, later), key=uuid.uuid4(), draft_id=draft.pk,
                         version=draft.version)  # fmt: skip
    assert refused(drafted) == "Entered on or before the opening's cutoff day."
    assert "leave it out" in drafted.value.suggested_next_action
    fresh = adjustments.prepare(
        authority(maker, MORNING_AFTER), reason="damage_after_acceptance", batch=batch,
        location=w.pharmacy, quantity="1", evidence="SYN broken strip",
    )  # fmt: skip
    adjustments.post(w_ctx(reviewer, later), key=uuid.uuid4(), draft_id=fresh.pk,
                     version=fresh.version)  # fmt: skip
    assert not counts.is_stale(StockOpening.objects.get(item=w.amoxil_500).count)


def test_posting_first_then_the_opening_is_refused_by_the_first_record_rule(
    w: ImportWorld,
) -> None:
    """The other order is S10's rule (D10-07): the opening must be the item's first record."""
    post_reference(
        w_ctx(make_person("syn-poster-ref", ["receipt.post"], w.at), w.at), uuid.uuid4(),
        lines=[Line(_batch(w), w.pharmacy, "5")],
    )  # fmt: skip
    batch = w.stage("stock", [stock_row("SYN-S1", "10", code=w.amoxil_500.sku, cost="1.00")])
    assert w.validate(batch) == {"rejected": 1}


def test_reversing_a_later_issue_is_not_refused_and_the_opening_reversal_lifts_the_guard(
    w: ImportWorld,
) -> None:
    opening = open_stock(w)
    who = person(w, "issuer")
    later = w.at + timedelta(minutes=5)
    posted = issue(w, who, drafted=later, posted=later)
    reverse_document(
        w_ctx(who, later), key=uuid.uuid4(), document_id=posted.document_id, reason="SYN undo"
    )
    reverse_document(
        w.ctx(w.second_reviewer, later), key=uuid.uuid4(), document_id=opening.document_id,
        reason="SYN wrong file",
    )  # fmt: skip
    # The opening is reversed: S02's reference poster may post an event before it again.
    post_reference(
        w_ctx(make_person("syn-poster-ref", ["receipt.post"], w.at), later), uuid.uuid4(),
        lines=[Line(Batch.objects.get(item=w.amoxil_500), w.pharmacy, "5")],
        occurred_at=w.at - timedelta(hours=1),
    )  # fmt: skip
    # Round 3 (GD-01): and the services post again, none of them held by the posted batch.
    service_postings(w, later + timedelta(minutes=10), "SYN-LOT-V")


def test_the_database_refuses_a_movement_before_the_observation(w: ImportWorld) -> None:
    """Around the services: S02's reference poster writes stock through the ledger only."""
    open_stock(w)
    poster = make_person("syn-poster-ref", ["receipt.post"], w.at)
    later = w.at + timedelta(minutes=5)
    lot = Batch.objects.get(item=w.amoxil_500)
    # The trigger and the services compare the same timestamps the same way (GC-01, GC-03):
    # the event at or before the observation, the posting date on or before the cutoff.
    for refused_event in (EVENING, OBSERVED):
        with pytest.raises(IntegrityError, match="opening stock of this medicine already"):
            post_reference(
                w_ctx(poster, later), uuid.uuid4(), lines=[Line(lot, w.pharmacy, "5")],
                occurred_at=refused_event,
            )  # fmt: skip
    with pytest.raises(IntegrityError, match="opening stock of this medicine already contains"):
        post_reference(
            w_ctx(poster, later), uuid.uuid4(), lines=[Line(lot, w.pharmacy, "5")],
            posting_date=CUTOFF,
        )  # fmt: skip
    post_reference(
        w_ctx(poster, later), uuid.uuid4(), lines=[Line(lot, w.pharmacy, "5")],
        occurred_at=OBSERVED + timedelta(microseconds=1),
    )  # fmt: skip
    post_reference(w_ctx(poster, later), uuid.uuid4(), lines=[Line(lot, w.pharmacy, "5")])


def test_an_item_with_an_earlier_count_is_not_opened(w: ImportWorld) -> None:
    """GC-01, R1-1: a count saved before the import (book 0, observed 10) would bound a period
    of its own from an empty shelf. The opening count must be the item's first count: the row
    is rejected at validation (and the posting checks again under the locks)."""
    maker = person(w, "maker")
    before = w.at - timedelta(minutes=30)
    lot = _batch(w)
    count = counts.start(authority(maker, before), item=w.amoxil_500, key=uuid.uuid4())
    counts.record_observation(
        authority(maker, before), count.pk, count.version, batch=lot, location=w.pharmacy,
        observed="10", method="counted_by", observer_name="SYN Counter",
    )  # fmt: skip
    count.refresh_from_db()
    counts.save(w_ctx(maker, before), key=uuid.uuid4(), count_id=count.pk, version=count.version)
    batch = w.stage("stock", [stock_row("SYN-S1", "10", code=w.amoxil_500.sku, cost="1.00")])
    assert w.validate(batch) == {"rejected": 1}


def test_a_count_observed_on_the_cutoff_day_is_never_applied(w: ImportWorld) -> None:
    """Review round 1 (R1-1), root gate GC-06: a count observed at or before the opening count
    is already in the opening. Ordinary use cannot make one (the import refuses an item with a
    count, and a later count observes after the cutoff day), so this one is made with the
    test's clock set back to the cutoff evening, after the opening. Book 10, observed 15, the
    medicine in full capture (so its differences are applied from the count review): with the
    opening count set aside it would be the item's latest count and apply +5; with the guard
    removed this test fails on that outcome (lock-removal record)."""
    modes.set_item_mode(
        w.authority(w.setup), w.amoxil_500.pk, mode="full_capture", level="", expected_mode="",
        expected_level="",
    )  # fmt: skip
    opening = open_stock(w)
    maker, applier = person(w, "maker"), person(w, "applier")
    count = counts.start(authority(maker, EVENING), item=w.amoxil_500, key=uuid.uuid4())
    counts.record_observation(
        authority(maker, EVENING), count.pk, count.version,
        batch=Batch.objects.get(item=w.amoxil_500), location=w.pharmacy, observed="15",
        method="counted_by", observer_name="SYN Counter",
    )  # fmt: skip
    count.refresh_from_db()
    counts.save(w_ctx(maker, EVENING), key=uuid.uuid4(), count_id=count.pk, version=count.version)
    periods.set_aside(
        authority(applier, w.at + timedelta(minutes=1)), opening.count_id, reason="SYN check"
    )
    with pytest.raises(ClinicError) as applied:
        adjustments.apply_count(
            w_ctx(applier, w.at + timedelta(minutes=5)), key=uuid.uuid4(), count_id=count.pk
        )
    assert refused(applied) == "Observed on or before the opening's cutoff day."
    assert not StockMovement.objects.filter(document__doc_type="adjustment").exists()


# --- round 2 of the root gate (RR-1, RR-2, RR-7) -----------------------------------------------


def _approved_stock(w: ImportWorld) -> Any:
    batch = w.stage("stock", [stock_row("SYN-S1", "10", code=w.amoxil_500.sku, cost="1.00")])
    w.validate(batch)
    w.submit(batch)
    w.approve(batch, CONTROL | {"quantities": {w.amoxil_500.sku: "10"}})
    batch.refresh_from_db()
    return batch


def test_an_approved_stock_opening_holds_its_medicine_until_it_posts(w: ImportWorld) -> None:
    """RR-2: a movement of the medicine after the cutoff day but before the import posts would
    make the import refuse the medicine for good (its opening must be its first record). While
    an approved batch waits, the stock services refuse and say to post the import first."""
    batch = _approved_stock(w)
    who = person(w, "issuer")
    later = w.at + timedelta(minutes=5)
    with pytest.raises(ClinicError) as waiting:
        issue(w, who, drafted=later, posted=later)
    assert waiting.value.message.startswith(HOLD)
    # The advice depends on when it happened (RS-3) and names who may abandon (RS-1).
    advice = waiting.value.suggested_next_action
    assert (
        f"If it happened on or before {CUTOFF:%Y-%m-%d}, it belongs on the import's count "
        "sheet, not here" in advice
    )
    assert "by its preparer, or by a person who may approve and post it" in advice
    assert "enter it with the time it happened once the import has posted" in advice
    assert not StockMovement.objects.filter(item=w.amoxil_500).exists()
    w.post(batch)
    issue(w, who, drafted=later, posted=later, occurred_at=MORNING_AFTER)


def test_a_count_saved_after_validation_refuses_the_submission(w: ImportWorld) -> None:
    """RR-7, then RS-5: a count saved between validation and submission is not rejected
    (validation ran before it) and not held (the hold starts at submission, GD-04); the
    submission checks the first record again, so the batch never holds a medicine it cannot
    open. The posting's own check is reached by the second of two waiting batches (T14)."""
    batch = w.stage("stock", [stock_row("SYN-S1", "10", code=w.amoxil_500.sku, cost="1.00")])
    w.validate(batch)
    maker = person(w, "maker")
    count = counts.start(authority(maker, w.at), item=w.amoxil_500, key=uuid.uuid4())
    counts.save(w_ctx(maker, w.at), key=uuid.uuid4(), count_id=count.pk, version=count.version)
    with pytest.raises(ClinicError) as submitted:
        w.submit(batch)
    assert "rows 1 got a stock record or count since validation" in submitted.value.message
    batch.refresh_from_db()
    assert batch.stage == "validated"


def test_a_bill_line_of_the_cutoff_day_is_before_the_opening_count(w: ImportWorld) -> None:
    """RR-1: the opening count is the shelf at the end of its day, so a bill-book line dated
    the cutoff day is before it: not in the first period, not a boundary line, and never
    assignable to the period after it. A line dated the next count's day still is one."""
    from clinic.issuing import references
    from clinic.issuing.models import BillLine
    from clinic.reconciliation.models import ReconciliationPeriod

    opening = open_stock(w)
    clerk = make_person(f"syn-clerk-{random_tag()}", ["reference.record", "catalogue.read"], w.at)
    maker = person(w, "maker")
    later = w.at + timedelta(hours=1)
    count = counts.start(authority(maker, later), item=w.amoxil_500, key=uuid.uuid4())
    counts.record_observation(
        authority(maker, later), count.pk, count.version,
        batch=Batch.objects.get(item=w.amoxil_500), location=w.pharmacy, observed="10",
        method="counted_by", observer_name="SYN Counter",
    )  # fmt: skip
    count.refresh_from_db()
    counts.save(w_ctx(maker, later), key=uuid.uuid4(), count_id=count.pk, version=count.version)

    def bill_line(on: date, number: str) -> Any:
        at = authority(clerk, later)
        draft = references.start_entry(
            at, source_type="bill_book", book="SYN-BOOK-A", page="1", number=number,
            for_issue=None,
        )  # fmt: skip
        draft = references.set_details(
            at, draft.pk, draft.version, bill_date=on, bill_type="ordinary"
        )
        references.add_entry_line(
            at, draft.pk, draft.version, item=w.amoxil_500, conversion=None, quantity="2"
        )
        draft.refresh_from_db()
        outcome = references.record(
            w_ctx(clerk, later), key=uuid.uuid4(), draft_id=draft.pk, version=draft.version
        )
        return BillLine.objects.get(bill__document_id=outcome.document_id)

    on_cutoff = bill_line(CUTOFF, "SYN-0001")
    on_count_day = bill_line(DAY_AFTER, "SYN-0002")
    period = ReconciliationPeriod.objects.get(closing_count=count)
    chosen, unassigned = periods.period_bill_lines(period)
    assert on_cutoff not in chosen
    assert unassigned == [on_count_day]
    reviewer = person(w, "reviewer")
    with pytest.raises(ClinicError) as assigned:
        periods.assign_boundary(
            w_ctx(reviewer, later), key=uuid.uuid4(), bill_line_id=on_cutoff.pk,
            count_id=opening.count_id, side="after",
        )  # fmt: skip
    assert "shelf at the end of its day" in assigned.value.message


# --- round 3 of the root gate (GD-01, GD-03, GD-04) --------------------------------------------


def deliver(w: ImportWorld, at: datetime, lot: str) -> Any:
    """Six tablets of SYN Amoxa 500 received at ``at`` (delivered the day after the cutoff);
    returns the supplier."""
    from clinic.purchasing import orders

    receiver, doctor = person(w, f"receiver-{lot}"), person(w, f"doctor-{lot}")
    supplier = orders.create_supplier(authority(w.setup, w.at), name=f"SYN Supplier {lot}")
    spec = LineSpec(pack=None, offered="6", accepted="6", rejected="0", lot=lot,
                    expiry=date(2027, 6, 30))  # fmt: skip
    found = saved_check(
        authority(receiver, at), supplier, [(w.amoxil_500, spec)], reference=f"SYN-DN-{lot}",
        delivery_date=DAY_AFTER,
    )  # fmt: skip
    found.refresh_from_db()
    receipt_posting.verify_and_post(
        w_ctx(doctor, at), key=uuid.uuid4(), check_id=found.pk, version=found.version
    )
    return supplier


def service_postings(w: ImportWorld, at: datetime, lot: str) -> None:
    """A delivery check, an issue, a supplier return and an adjustment of SYN Amoxa 500, each
    through its own service (the guard's callers), at ``at``."""

    supplier = deliver(w, at, lot)
    doctor = person(w, f"doctor-{lot}")
    issue(w, person(w, f"issuer-{lot}"), drafted=at, posted=at)
    layer = StockLayer.objects.get(batch__lot=lot)
    returns.dispatch_return(
        w_ctx(doctor, at), key=uuid.uuid4(), supplier_id=supplier.pk, dispatch_date=DAY_AFTER,
        reference=f"SYN-RN-{lot}", reason="damaged",
        lines=[returns.ReturnLineInput(layer_id=layer.pk, quantity="1", evidence="SYN note")],
    )  # fmt: skip
    maker, reviewer = person(w, f"maker-{lot}"), person(w, f"reviewer-{lot}")
    draft = adjustments.prepare(
        authority(maker, at), reason="damage_after_acceptance", batch=layer.batch,
        location=w.pharmacy, quantity="1", evidence="SYN broken strip",
    )  # fmt: skip
    adjustments.post(w_ctx(reviewer, at), key=uuid.uuid4(), draft_id=draft.pk,
                     version=draft.version)  # fmt: skip


def _submitted_stock(w: ImportWorld) -> Any:
    batch = w.stage("stock", [stock_row("SYN-S1", "10", code=w.amoxil_500.sku, cost="1.00")])
    w.validate(batch)
    w.submit(batch)
    batch.refresh_from_db()
    return batch


def test_a_submitted_stock_import_holds_its_medicine_until_withdrawn(w: ImportWorld) -> None:
    """GD-04: the hold starts at submission (approval waits for the day after the cutoff), and
    withdrawing releases it. GD-03: an S05 count is held too."""
    from clinic.imports import staging

    batch = _submitted_stock(w)
    who = person(w, "issuer")
    later = w.at + timedelta(minutes=5)
    with pytest.raises(ClinicError) as waiting:
        issue(w, who, drafted=later, posted=later)
    assert waiting.value.message.startswith(HOLD)
    with pytest.raises(ClinicError) as counted:
        counts.start(authority(person(w, "counter"), later), item=w.amoxil_500, key=uuid.uuid4())
    assert counted.value.message.startswith(HOLD)
    assert list(counted.value.field_errors) == ["item"]
    staging.withdraw(w.authority(), batch.pk, batch.version)
    service_postings(w, later, "SYN-LOT-W")


def test_an_approved_stock_import_abandoned_releases_its_medicine(w: ImportWorld) -> None:
    """GD-01 sequence A: an approved batch that cannot post is abandoned, as `staging.abandon`
    promises; its medicines are no longer held."""
    from clinic.imports import staging

    batch = _approved_stock(w)
    later = w.at + timedelta(minutes=5)
    issuer = person(w, "issuer")
    with pytest.raises(ClinicError) as waiting:
        issue(w, issuer, drafted=later, posted=later)
    assert waiting.value.message.startswith(HOLD)
    # The refused issue's draft stays; it is abandoned (a count waits for earlier drafts).
    held = IssueDraft.objects.get(item=w.amoxil_500, status="draft")
    issues.abandon(authority(issuer, later), held.pk, held.version, reason="SYN held")
    batch.refresh_from_db()
    staging.abandon(w.authority(), batch.pk, batch.version, reason="SYN cannot post")
    service_postings(w, later, "SYN-LOT-A")
    # GE-06: and the medicine is counted and applied (book 6 - 2 - 1 - 1 = 2, shelf 3).
    count = count_and_apply(w, later + timedelta(minutes=5), "3")
    assert adjustments.applied_document(count) is not None
    assert on_hand(Batch.objects.get(item=w.amoxil_500), w.pharmacy) == Decimal(3)


def test_a_count_started_before_submission_is_cancelled_and_the_import_posts(
    w: ImportWorld,
) -> None:
    """GD-03, RS-5, RS-8: a count started after validation would make the import refuse the
    medicine. The submission refuses while it is open (the save's hold is defence in depth
    for a count racing the submission); cancelling the count is the way out, and the import
    then submits, approves and posts."""
    maker = person(w, "maker")
    batch = w.stage("stock", [stock_row("SYN-S1", "10", code=w.amoxil_500.sku, cost="1.00")])
    w.validate(batch)
    count = counts.start(authority(maker, w.at), item=w.amoxil_500, key=uuid.uuid4())
    with pytest.raises(ClinicError) as submitted:
        w.submit(batch)
    assert "got a stock record or count since validation" in submitted.value.message
    count.refresh_from_db()
    counts.cancel(authority(maker, w.at), count.pk, count.version, reason="SYN not needed")
    batch.refresh_from_db()
    w.submit(batch)
    w.approve(batch, CONTROL | {"quantities": {w.amoxil_500.sku: "10"}})
    batch.refresh_from_db()
    w.post(batch)
    assert StockOpening.objects.filter(item=w.amoxil_500).count() == 1


def test_a_second_person_who_may_post_abandons_a_held_batch(w: ImportWorld) -> None:
    """RS-1: a batch that cannot post must not hold its medicines for good when its preparer
    is away or has left. A second person who holds every permission its approval and posting
    need abandons it; a second preparer without them cannot."""
    from clinic.imports import staging
    from clinic.imports.testing import PREPARER_CAPABILITIES
    from clinic.shared.errors import ErrorCode

    batch = _approved_stock(w)
    other = make_person(f"syn-preparer2-{random_tag()}", PREPARER_CAPABILITIES, w.at)
    with pytest.raises(ClinicError) as forbidden:
        staging.abandon(authority(other, w.at), batch.pk, batch.version, reason="SYN stuck")
    assert forbidden.value.code is ErrorCode.FORBIDDEN
    staging.abandon(
        authority(w.reviewer, w.at), batch.pk, batch.version, reason="SYN preparer left"
    )
    batch.refresh_from_db()
    assert batch.status == "abandoned"
    service_postings(w, w.at + timedelta(minutes=5), "SYN-LOT-B")


def test_two_waiting_stock_imports_of_one_medicine_do_not_hold_each_other(
    w: ImportWorld,
) -> None:
    """RS-2, RS-6: the first to post opens the medicine (its posting is not held by the
    other); the other is refused at its posting (T14) and holds nothing once the opening
    stands: issues and counts of the medicine go on."""
    batches = []
    for source in ("SYN-S1", "SYN-S2"):
        batch = w.stage("stock", [stock_row(source, "10", code=w.amoxil_500.sku, cost="1.00")])
        w.validate(batch)
        w.submit(batch)
        w.approve(batch, CONTROL | {"quantities": {w.amoxil_500.sku: "10"}})
        batch.refresh_from_db()
        batches.append(batch)
    w.post(batches[0])
    with pytest.raises(ClinicError) as second:
        w.post(batches[1])
    assert "its opening must be its first record" in second.value.message
    later = w.at + timedelta(minutes=5)
    issue(w, person(w, "issuer"), drafted=later, posted=later, occurred_at=MORNING_AFTER)
    counts.start(authority(person(w, "counter"), later), item=w.amoxil_500, key=uuid.uuid4())


def test_a_medicine_moved_after_validation_refuses_the_submission(w: ImportWorld) -> None:
    """RS-5: a delivery between validation and submission is not held; submitting then would
    hold medicines the batch can never open, so the submission refuses, naming the row."""
    batch = w.stage("stock", [stock_row("SYN-S1", "10", code=w.amoxil_500.sku, cost="1.00")])
    w.validate(batch)
    deliver(w, w.at + timedelta(minutes=5), "SYN-LOT-M")
    with pytest.raises(ClinicError) as submitted:
        w.submit(batch)
    assert "rows 1 got a stock record or count since validation" in submitted.value.message


def test_a_delivery_check_of_a_held_medicine_is_refused(w: ImportWorld) -> None:
    """RS-8: the hold refuses a delivery check too (returns and adjustments need stock of the
    medicine, which a held medicine has none of)."""
    from clinic.purchasing import orders

    _submitted_stock(w)
    later = w.at + timedelta(minutes=5)
    supplier = orders.create_supplier(authority(w.setup, w.at), name="SYN Supplier H")
    spec = LineSpec(pack=None, offered="6", accepted="6", rejected="0", lot="SYN-LOT-H",
                    expiry=date(2027, 6, 30))  # fmt: skip
    found = saved_check(
        authority(person(w, "receiver"), later), supplier, [(w.amoxil_500, spec)],
        reference="SYN-DN-H", delivery_date=DAY_AFTER,
    )  # fmt: skip
    found.refresh_from_db()
    with pytest.raises(ClinicError) as checked:
        receipt_posting.verify_and_post(
            w_ctx(person(w, "doctor"), later), key=uuid.uuid4(), check_id=found.pk,
            version=found.version,
        )  # fmt: skip
    assert checked.value.message.startswith(HOLD)
    assert not StockMovement.objects.filter(item=w.amoxil_500).exists()


def test_a_reversal_refused_by_the_hold_says_to_abandon_first(w: ImportWorld) -> None:
    """RS-7: a reversal of a held medicine's document cannot be entered later with its own
    time; the advice says the import is abandoned first. Only a movement racing the
    submission leaves such a document, so the refusal is asked directly."""
    from clinic.operations import cutoffs

    _submitted_stock(w)
    with pytest.raises(ClinicError) as reversed_:
        cutoffs.refuse_stock_before_opening(
            w.amoxil_500.pk, event_at=w.at, dates=[DAY_AFTER], field="posting_date",
            reversal=True,
        )  # fmt: skip
    assert reversed_.value.message.startswith(HOLD)
    assert reversed_.value.suggested_next_action.endswith("then this is reversed.")


# --- root gate round 3 (GE-03, GE-06): counting after a reversed opening or an abandoned batch -


def count_and_apply(w: ImportWorld, at: datetime, observed: str) -> Any:
    """Count SYN Amoxa 500 (one batch, at the pharmacy) as ``observed``, save it and apply
    its differences: from the period in count-derived mode, else as a count correction."""
    maker, applier = person(w, "maker"), person(w, "applier")
    count = counts.start(authority(maker, at), item=w.amoxil_500, key=uuid.uuid4())
    first = Batch.objects.get(item=w.amoxil_500)
    count.refresh_from_db()
    counts.record_observation(
        authority(maker, at), count.pk, count.version, batch=first, location=w.pharmacy,
        observed=observed, method="counted_by", observer_name="SYN Counter",
    )  # fmt: skip
    count.refresh_from_db()
    counts.save(w_ctx(maker, at), key=uuid.uuid4(), count_id=count.pk, version=count.version)
    period = periods.period_of(count)
    if period is not None and period.mode == "count_derived":
        periods.post_usage(w_ctx(applier, at + timedelta(minutes=1)), key=uuid.uuid4(),
                           period_id=period.pk)  # fmt: skip
    else:
        adjustments.apply_count(
            w_ctx(applier, at + timedelta(minutes=1)), key=uuid.uuid4(), count_id=count.pk
        )
    return count


@pytest.mark.parametrize("mode", ["count_derived", "full_capture"])
def test_after_a_reversed_opening_the_medicine_is_counted_and_applied(
    w: ImportWorld, mode: str
) -> None:
    """GE-03, GE-06: the way back after a reversed stock opening is a count whose differences
    are applied. The reversal sets the opening count aside, so the next count is the
    medicine's first: no period (before the fix its period read opening 10, receipts -10,
    closing 7, usage -7, reported as found stock), and the count's +7 is applied from a book
    of 0 in either mode (count-derived mode applies a first count like full capture)."""
    if mode == "full_capture":
        modes.set_item_mode(
            w.authority(w.setup), w.amoxil_500.pk, mode="full_capture", level="",
            expected_mode="", expected_level="",
        )  # fmt: skip
    opening = open_stock(w)
    later = w.at + timedelta(minutes=5)
    reverse_document(
        w.ctx(w.second_reviewer, later), key=uuid.uuid4(), document_id=opening.document_id,
        reason="SYN wrong file",
    )  # fmt: skip
    assert CountSetAside.objects.filter(count_id=opening.count_id).exists()
    count = count_and_apply(w, later + timedelta(minutes=5), "7")
    assert periods.period_of(count) is None
    assert on_hand(Batch.objects.get(item=w.amoxil_500), w.pharmacy) == Decimal(7)
    assert adjustments.applied_document(count) is not None


def test_a_stock_opening_with_a_later_count_is_not_reversed(w: ImportWorld) -> None:
    """GE-03: once a later count closes the opening count's period, the opening count is not
    the latest and cannot be set aside, so the opening is not reversed (S05's reason is
    given); the later count is set aside first, as S05 allows."""
    opening = open_stock(w)
    later = w.at + timedelta(minutes=5)
    maker = person(w, "maker")
    count = counts.start(authority(maker, later), item=w.amoxil_500, key=uuid.uuid4())
    count.refresh_from_db()
    counts.save(w_ctx(maker, later), key=uuid.uuid4(), count_id=count.pk, version=count.version)
    with pytest.raises(ClinicError) as refused_:
        reverse_document(
            w.ctx(w.second_reviewer, later), key=uuid.uuid4(), document_id=opening.document_id,
            reason="SYN wrong file",
        )  # fmt: skip
    assert refused_.value.message.startswith("This stock opening's count cannot be set aside")
    assert "set the later count aside first" in refused_.value.message
    assert not CountSetAside.objects.filter(count_id=opening.count_id).exists()
    periods.set_aside(authority(person(w, "reviewer"), later), count.pk, reason="SYN redo")
    reverse_document(
        w.ctx(w.second_reviewer, later), key=uuid.uuid4(), document_id=opening.document_id,
        reason="SYN wrong file",
    )  # fmt: skip
    assert CountSetAside.objects.filter(count_id=opening.count_id).exists()
