"""Post an issue of stock through the S02 kernel and the S02 ledger (S04; T03, T04, T05, T19).

Expected values are written out by hand: a strip is 10 tablets, FEFO runs by the last usable
day, then lot, and a receipt layer is consumed first in, first out. Everything is synthetic.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest
from django.apps import apps
from django.db import models as dj_models

from clinic.catalogue import services as catalogue
from clinic.finance.models import Allocation, Journal, JournalLine, Obligation, Settlement
from clinic.identity.models import User
from clinic.identity.testing import Clock
from clinic.inventory import ledger
from clinic.inventory import services as inventory
from clinic.inventory.models import Batch, LayerAllocation, StockLayer, StockMovement, StockScope
from clinic.issuing import issues
from clinic.issuing.models import BillEntryDraft, BillLine, BillReference, IssueDraft
from clinic.issuing.testing import IssueWorld, make_counter
from clinic.operations.kernel import Outcome
from clinic.operations.models import AuditEvent, PostedDocument
from clinic.operations.reversal import reverse_document
from clinic.operations.testing import random_tag
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db


def code_of(call: Callable[[], object]) -> ErrorCode:
    with pytest.raises(ClinicError) as raised:
        call()
    return raised.value.code


def register(w: IssueWorld, lot: str, expiry: date | None, precision: str = "day") -> Batch:
    return inventory.register_batch(
        w.stock.ctx().authority, w.item, lot=lot, expiry_date=expiry, expiry_precision=precision
    )


def lots(outcome: Outcome) -> list[tuple[str, str]]:
    return [(row["lot"], row["quantity"]) for row in outcome.result["batches"]]


def issue_documents() -> int:
    return PostedDocument.objects.filter(doc_type="issue", purpose="post").count()


def post_raw(
    w: IssueWorld,
    draft: IssueDraft,
    *,
    purpose: str = "dispense",
    note: str = "",
    book: str = "",
    number: str = "",
    pending: str = "",
    occurred_at: datetime | None = None,
    key: object | None = None,
    user: User | None = None,
) -> Outcome:
    """Post with the step 2 values exactly as given (the harness helper hides combinations)."""
    return issues.post(
        w.ctx(user=user),
        key=key or uuid.uuid4(),
        draft_id=draft.pk,
        version=draft.version,
        purpose=purpose,
        purpose_note=note,
        bill_book=book,
        bill_number=number,
        pending_reason=pending,
        occurred_at=occurred_at,
    )


def assert_nothing_posted(draft: IssueDraft, version: int) -> None:
    assert issue_documents() == 0
    assert not StockMovement.objects.filter(kind="issue").exists()
    draft.refresh_from_db()
    assert (draft.status, draft.version) == ("draft", version)
    assert draft.posted_document is None
    assert ledger.verify_projections() == []


# --- FEFO ---


def test_fefo_takes_the_earlier_expiry_first_and_then_the_next_batch(
    issue_world: IssueWorld,
) -> None:
    w = issue_world
    w.receive(w.batch_b, "5")  # received first, but expires later
    w.receive(w.batch_a, "3")
    outcome = w.issue("4")
    assert outcome.document_number == "ISS-000001"
    assert lots(outcome) == [("SYN-A", "3.000000"), ("SYN-B", "1.000000")]
    assert outcome.result["batch_choice"] == "fefo"
    assert outcome.result["movements"] == 2
    assert outcome.result["quantity_base"] == "4.000000"
    assert outcome.result["unit"] == "tablet"
    assert outcome.result["available_after"] == "4.000000"
    assert ledger.on_hand(w.batch_a, w.pharmacy) == Decimal(0)
    assert ledger.on_hand(w.batch_b, w.pharmacy) == Decimal(4)
    moves = StockMovement.objects.filter(document__doc_type="issue").order_by("line_no")
    assert [(m.kind, m.batch_id, m.delta) for m in moves] == [
        ("issue", w.batch_a.pk, Decimal(-3)),
        ("issue", w.batch_b.pk, Decimal(-1)),
    ]
    assert ledger.verify_projections() == []


def test_one_batch_is_enough_when_it_holds_the_whole_quantity(issue_world: IssueWorld) -> None:
    w = issue_world
    w.receive(w.batch_a, "3")
    w.receive(w.batch_b, "5")
    outcome = w.issue("2")
    assert lots(outcome) == [("SYN-A", "2.000000")]
    assert ledger.on_hand(w.batch_a, w.pharmacy) == Decimal(1)
    assert ledger.on_hand(w.batch_b, w.pharmacy) == Decimal(5)
    movement = StockMovement.objects.get(document__doc_type="issue")
    assert movement.entered_quantity == Decimal(2)  # a single line keeps what was entered
    assert movement.reason == "fefo"


@pytest.mark.parametrize(
    ("lot", "expiry", "first"),
    [
        # Month-only 2027-07 ends on 2027-06-30, the same last usable day as SYN-A: the lot decides.
        ("SYN-0M", date(2027, 7, 1), "SYN-0M"),
        ("SYN-ZM", date(2027, 7, 1), "SYN-A"),
        # Month-only 2027-06 ends on 2027-05-31, a month before SYN-A, whatever its lot.
        ("SYN-ZZ", date(2027, 6, 1), "SYN-ZZ"),
        # Month-only 2027-08 ends on 2027-07-31, after SYN-A.
        ("SYN-0N", date(2027, 8, 1), "SYN-A"),
    ],
)
def test_month_only_expiry_sorts_by_its_last_usable_day_then_lot(
    issue_world: IssueWorld, lot: str, expiry: date, first: str
) -> None:
    w = issue_world
    month_batch = register(w, lot, expiry, "month")
    assert month_batch.expiry_precision == "month"
    w.receive(w.batch_a, "3")
    w.receive(month_batch, "3")
    outcome = w.issue("4")
    other = lot if first == "SYN-A" else "SYN-A"
    assert lots(outcome) == [(first, "3.000000"), (other, "1.000000")]
    assert ledger.verify_projections() == []


def test_two_receipt_layers_of_one_batch_are_consumed_first_in_first_out(
    issue_world: IssueWorld,
) -> None:
    w = issue_world
    w.receive(w.batch_a, "2")
    w.receive(w.batch_a, "3")
    outcome = w.issue("4")
    assert lots(outcome) == [("SYN-A", "4.000000")]
    layers = list(StockLayer.objects.filter(batch=w.batch_a).order_by("origin_sequence"))
    assert [(layer.original, layer.remaining) for layer in layers] == [
        (Decimal(2), Decimal(0)),
        (Decimal(3), Decimal(1)),
    ]
    allocations = LayerAllocation.objects.filter(movement__document__doc_type="issue")
    assert sorted((a.layer_id, a.quantity) for a in allocations) == sorted(
        [(layers[0].pk, Decimal(2)), (layers[1].pk, Decimal(2))]
    )
    assert ledger.on_hand(w.batch_a, w.pharmacy) == Decimal(1)
    assert ledger.verify_projections() == []


# --- batches that may not be issued ---


def test_an_expired_batch_is_skipped_by_fefo_and_refused_as_an_override(
    issue_world: IssueWorld,
) -> None:
    w = issue_world
    old = register(w, "SYN-OLD", date(2026, 10, 31))
    w.receive(old, "5")
    w.receive(w.batch_b, "5")
    outcome = w.issue("2")
    assert lots(outcome) == [("SYN-B", "2.000000")]
    assert ledger.on_hand(old, w.pharmacy) == Decimal(5)
    assert (
        code_of(lambda: w.draft("1", batch=old, reason="SYN shelf")) is ErrorCode.BATCH_NOT_USABLE
    )
    assert (
        code_of(lambda: w.issue("1", batch=old, reason="SYN shelf")) is ErrorCode.BATCH_NOT_USABLE
    )
    assert IssueDraft.objects.count() == 1  # the refused starts saved nothing


def test_only_expired_stock_cannot_be_issued_at_all(issue_world: IssueWorld) -> None:
    w = issue_world
    old = register(w, "SYN-OLD", date(2026, 11, 2))
    w.receive(old, "5")
    draft = w.draft("1")
    assert code_of(lambda: w.post(draft)) is ErrorCode.INSUFFICIENT_STOCK
    assert_nothing_posted(draft, 1)


@pytest.mark.parametrize("kind", ["no_lot", "no_expiry", "quarantined"])
def test_held_unverified_and_quarantined_batches_are_never_issued(
    issue_world: IssueWorld, kind: str
) -> None:
    w = issue_world
    if kind == "no_lot":
        bad = register(w, "", date(2026, 12, 31))
        assert bad.provenance_status == "unverified"
    elif kind == "no_expiry":
        bad = register(w, "SYN-NOEXP", None, "unknown")
        assert bad.provenance_status == "unverified"
    else:
        bad = register(w, "SYN-A", date(2027, 7, 31))  # the lot of batch_a, another expiry
        assert bad.provenance_status == "quarantined"
    w.receive(bad, "5")
    w.receive(w.batch_b, "5")
    outcome = w.issue("3")
    assert lots(outcome) == [("SYN-B", "3.000000")]
    assert ledger.on_hand(bad, w.pharmacy) == Decimal(5)
    # Even the whole shelf (8 tablets) cannot be reached by counting the unusable batch.
    big = w.draft("8")
    assert code_of(lambda: w.post(big)) is ErrorCode.INSUFFICIENT_STOCK
    # An explicit choice does not beat the prohibition, at step 1 or at posting.
    assert (
        code_of(lambda: w.draft("1", batch=bad, reason="SYN shelf")) is ErrorCode.BATCH_NOT_USABLE
    )
    assert ledger.verify_projections() == []


def test_a_batch_that_becomes_expired_after_step_1_is_refused_at_posting(
    issue_world: IssueWorld,
) -> None:
    w = issue_world
    w.receive(w.batch_a, "5")
    w.receive(w.batch_b, "5")
    draft = w.draft("2", batch=w.batch_a, reason="SYN shelf")  # usable on 2026-11-03
    later = datetime(2027, 7, 1, 9, 0, tzinfo=UTC)  # batch_a ended on 2027-06-30
    assert code_of(lambda: w.post(draft, at=later)) is ErrorCode.BATCH_NOT_USABLE
    assert_nothing_posted(draft, 1)
    # The same draft posts today, from the chosen batch.
    outcome = w.post(draft)
    assert lots(outcome) == [("SYN-A", "2.000000")]


def test_fefo_posted_after_the_first_batch_expired_takes_the_next_one(
    issue_world: IssueWorld,
) -> None:
    w = issue_world
    w.receive(w.batch_a, "5")
    w.receive(w.batch_b, "5")
    outcome = w.post(w.draft("2"), at=datetime(2027, 7, 1, 9, 0, tzinfo=UTC))
    assert lots(outcome) == [("SYN-B", "2.000000")]
    assert ledger.on_hand(w.batch_a, w.pharmacy) == Decimal(5)


@pytest.mark.parametrize(
    ("precision", "expiry", "when", "usable"),
    [
        ("day", date(2026, 11, 4), datetime(2026, 11, 4, 23, 30, tzinfo=UTC), True),
        ("day", date(2026, 11, 4), datetime(2026, 11, 5, 0, 30, tzinfo=UTC), False),
        # A month-only expiry ends at the start of the month: the first day is already too late.
        ("month", date(2026, 12, 1), datetime(2026, 11, 30, 23, 30, tzinfo=UTC), True),
        ("month", date(2026, 12, 1), datetime(2026, 12, 1, 0, 30, tzinfo=UTC), False),
    ],
)
def test_day_expiry_is_usable_through_its_date_and_month_expiry_ends_at_the_month_start(
    issue_world: IssueWorld, precision: str, expiry: date, when: datetime, usable: bool
) -> None:
    w = issue_world
    batch = register(w, "SYN-EDGE", expiry, precision)
    w.receive(batch, "5")
    draft = w.draft("2", batch=batch, reason="SYN shelf")
    if usable:
        assert lots(w.post(draft, at=when)) == [("SYN-EDGE", "2.000000")]
    else:
        assert code_of(lambda: w.post(draft, at=when)) is ErrorCode.BATCH_NOT_USABLE
        assert_nothing_posted(draft, 1)


# --- the override ---


def test_an_override_needs_a_reason_and_a_reason_needs_an_override(issue_world: IssueWorld) -> None:
    w = issue_world
    w.receive(w.batch_a, "5")
    w.receive(w.batch_b, "5")
    assert code_of(lambda: w.draft("1", batch=w.batch_b)) is ErrorCode.INVALID_VALUE
    assert code_of(lambda: w.draft("1", batch=w.batch_b, reason="   ")) is ErrorCode.INVALID_VALUE
    assert code_of(lambda: w.draft("1", reason="SYN no batch")) is ErrorCode.INVALID_VALUE
    assert not IssueDraft.objects.exists()


def test_an_override_batch_with_too_little_stock_is_refused_even_if_fefo_could_cover(
    issue_world: IssueWorld,
) -> None:
    w = issue_world
    w.receive(w.batch_a, "3")
    w.receive(w.batch_b, "2")
    draft = w.draft("4", batch=w.batch_b, reason="SYN shelf")
    assert code_of(lambda: w.post(draft)) is ErrorCode.INSUFFICIENT_STOCK
    assert_nothing_posted(draft, 1)
    assert lots(w.issue("4")) == [("SYN-A", "3.000000"), ("SYN-B", "1.000000")]  # FEFO does cover


def test_a_valid_override_of_the_later_batch_posts_only_from_that_batch(
    issue_world: IssueWorld,
) -> None:
    w = issue_world
    w.receive(w.batch_a, "3")
    w.receive(w.batch_b, "5")
    outcome = w.issue("2", batch=w.batch_b, reason="SYN customer wants the long-dated strip")
    assert outcome.result["batch_choice"] == "override"
    assert lots(outcome) == [("SYN-B", "2.000000")]
    assert ledger.on_hand(w.batch_a, w.pharmacy) == Decimal(3)
    assert ledger.on_hand(w.batch_b, w.pharmacy) == Decimal(3)
    draft = IssueDraft.objects.get()
    assert (draft.batch_id, draft.override_reason) == (
        w.batch_b.pk,
        "SYN customer wants the long-dated strip",
    )
    assert StockMovement.objects.get(document__doc_type="issue").reason == "override"


def test_a_batch_of_another_item_is_refused(issue_world: IssueWorld) -> None:
    w = issue_world
    other = catalogue.create_item(
        w.stock.ctx().authority,
        sku=f"SYN-{random_tag(8)}",
        display_name=f"SYN Other {random_tag(6)}",
        strength_text="10 mg",
        dosage_form="tablet",
        base_unit="tablet",
        quantum="1",
    )
    foreign = inventory.register_batch(
        w.stock.ctx().authority,
        other,
        lot="SYN-F",
        expiry_date=date(2027, 12, 31),
        expiry_precision="day",
    )
    assert (
        code_of(lambda: w.draft("1", batch=foreign, reason="SYN wrong")) is ErrorCode.INVALID_VALUE
    )


def test_held_stock_at_the_hold_location_is_never_issued(issue_world: IssueWorld) -> None:
    w = issue_world
    w.receive(w.batch_a, "5", location=w.stock.hold)
    w.receive(w.batch_a, "2")
    draft = w.draft("3")
    assert code_of(lambda: w.post(draft)) is ErrorCode.INSUFFICIENT_STOCK
    assert_nothing_posted(draft, 1)
    assert lots(w.issue("2")) == [("SYN-A", "2.000000")]
    assert ledger.on_hand(w.batch_a, w.stock.hold) == Decimal(5)
    assert ledger.on_hand(w.batch_a, w.pharmacy) == Decimal(0)
    # With the shelf empty, the held tablets are still not offered.
    again = w.draft("1")
    assert code_of(lambda: w.post(again)) is ErrorCode.INSUFFICIENT_STOCK


# --- quantity ---


def test_insufficient_stock_overall_writes_nothing(issue_world: IssueWorld) -> None:
    w = issue_world
    w.receive(w.batch_a, "3")
    w.receive(w.batch_b, "2")
    draft = w.draft("6")
    with pytest.raises(ClinicError) as raised:
        w.post(draft)
    assert raised.value.code is ErrorCode.INSUFFICIENT_STOCK
    assert raised.value.field_errors is not None
    assert raised.value.field_errors["quantity"] == ("Only 5.000000 tablet available now.",)
    assert_nothing_posted(draft, 1)
    assert ledger.on_hand(w.batch_a, w.pharmacy) == Decimal(3)
    assert ledger.on_hand(w.batch_b, w.pharmacy) == Decimal(2)


def test_stock_is_never_oversold_by_a_second_issue(issue_world: IssueWorld) -> None:
    w = issue_world
    w.receive(w.batch_a, "5")
    first = w.draft("4")
    second = w.draft("4")
    w.post(first)
    assert code_of(lambda: w.post(second)) is ErrorCode.INSUFFICIENT_STOCK
    assert ledger.on_hand(w.batch_a, w.pharmacy) == Decimal(1)
    assert issue_documents() == 1
    assert ledger.verify_projections() == []


def test_a_pack_quantity_is_converted_exactly(issue_world: IssueWorld) -> None:
    w = issue_world
    w.receive(w.batch_a, "30")
    draft = w.draft("2", pack="strip")
    assert (draft.entered_quantity, draft.quantity_base) == (Decimal(2), Decimal(20))
    outcome = w.post(draft)
    assert outcome.result["quantity_base"] == "20.000000"
    assert ledger.on_hand(w.batch_a, w.pharmacy) == Decimal(10)
    movement = StockMovement.objects.get(document__doc_type="issue")
    assert movement.delta == Decimal(-20)
    assert movement.entered_quantity == Decimal(2)  # in strips, as entered
    assert movement.conversion is not None and movement.conversion.unit_label == "strip"


def test_half_a_strip_is_exactly_five_tablets(issue_world: IssueWorld) -> None:
    w = issue_world
    draft = w.draft("0.5", pack="strip")
    assert draft.quantity_base == Decimal(5)


@pytest.mark.parametrize(
    ("quantity", "pack"), [("1.5", None), ("0.55", "strip"), ("2.0000001", None)]
)
def test_a_quantity_that_is_not_a_whole_tablet_is_refused_and_saves_nothing(
    issue_world: IssueWorld, quantity: str, pack: str | None
) -> None:
    w = issue_world
    with pytest.raises(ClinicError) as raised:
        w.draft(quantity, pack=pack)
    assert raised.value.code in (ErrorCode.UNIT_PRECISION, ErrorCode.INVALID_VALUE)
    assert raised.value.field_errors is not None and "quantity" in raised.value.field_errors
    assert not IssueDraft.objects.exists()


@pytest.mark.parametrize("quantity", ["0", "-1", "abc"])
def test_zero_negative_and_unreadable_quantities_are_refused(
    issue_world: IssueWorld, quantity: str
) -> None:
    w = issue_world
    assert code_of(lambda: w.draft(quantity)) in (ErrorCode.INVALID_VALUE, ErrorCode.UNIT_PRECISION)
    assert not IssueDraft.objects.exists()


# --- purpose and pending reason ---


@pytest.mark.parametrize("purpose", ["clinic_use", "other_approved"])
def test_a_non_sale_purpose_needs_its_note_and_is_pending_as_non_sale(
    issue_world: IssueWorld, purpose: str
) -> None:
    w = issue_world
    w.receive(w.batch_a, "5")
    draft = w.draft("1")
    assert code_of(lambda: post_raw(w, draft, purpose=purpose)) is ErrorCode.INVALID_VALUE
    assert (
        code_of(lambda: post_raw(w, draft, purpose=purpose, note="  ")) is ErrorCode.INVALID_VALUE
    )
    assert_nothing_posted(draft, 1)
    outcome = post_raw(w, draft, purpose=purpose, note="SYN dressing room stock")
    assert outcome.result["reference_state"] == "pending"
    assert outcome.result["reference"] == "pending: Non-sale use with purpose"
    draft.refresh_from_db()
    assert (draft.purpose, draft.purpose_note, draft.pending_reason) == (
        purpose,
        "SYN dressing room stock",
        "non_sale",
    )
    assert (draft.bill_book, draft.bill_number) == ("", "")


def test_a_non_sale_use_takes_no_other_reason_and_no_bill(full_capture: IssueWorld) -> None:
    w = full_capture
    w.receive(w.batch_a, "5")
    draft = w.draft("1")
    kwargs: dict[str, Any] = {"purpose": "clinic_use", "note": "SYN clinic"}
    assert (
        code_of(lambda: post_raw(w, draft, pending="bill_later", **kwargs))
        is ErrorCode.INVALID_VALUE
    )
    assert code_of(lambda: post_raw(w, draft, book="SYN-BOOK-A", number="1", **kwargs)) is (
        ErrorCode.INVALID_VALUE
    )
    assert_nothing_posted(draft, 1)
    assert BillReference.objects.count() == 0


def test_a_dispensed_issue_cannot_carry_the_non_sale_reason(issue_world: IssueWorld) -> None:
    w = issue_world
    w.receive(w.batch_a, "5")
    draft = w.draft("1")
    assert code_of(lambda: post_raw(w, draft, pending="non_sale")) is ErrorCode.INVALID_VALUE
    assert_nothing_posted(draft, 1)


def test_a_dispensed_issue_needs_a_bill_or_one_listed_reason(issue_world: IssueWorld) -> None:
    w = issue_world
    w.receive(w.batch_a, "5")
    draft = w.draft("1")
    assert code_of(lambda: post_raw(w, draft)) is ErrorCode.INVALID_VALUE  # neither
    assert code_of(lambda: post_raw(w, draft, pending="lost")) is ErrorCode.INVALID_VALUE
    assert code_of(lambda: post_raw(w, draft, purpose="gift", pending="unknown")) is (
        ErrorCode.INVALID_VALUE
    )
    assert code_of(lambda: post_raw(w, draft, purpose="")) is ErrorCode.INVALID_VALUE
    assert_nothing_posted(draft, 1)
    for number, reason in enumerate(["bill_later", "other_writer", "unknown"], start=1):
        outcome = w.issue("1", pending=reason)
        assert outcome.result["reference_state"] == "pending"
        assert (
            IssueDraft.objects.get(posted_document_id=outcome.document_id).pending_reason == reason
        )
        assert issue_documents() == number


def test_a_bill_and_a_pending_reason_together_are_refused(full_capture: IssueWorld) -> None:
    w = full_capture
    w.receive(w.batch_a, "5")
    draft = w.draft("1")
    both: dict[str, Any] = {"book": "SYN-BOOK-A", "number": "7", "pending": "bill_later"}
    assert code_of(lambda: post_raw(w, draft, **both)) is ErrorCode.INVALID_VALUE
    assert code_of(lambda: post_raw(w, draft, book="SYN-BOOK-A")) is ErrorCode.INVALID_VALUE
    assert code_of(lambda: post_raw(w, draft, number="7")) is ErrorCode.INVALID_VALUE
    assert_nothing_posted(draft, 1)
    assert BillReference.objects.count() == 0


def test_step_2_can_be_saved_as_a_draft_and_posted_later(issue_world: IssueWorld) -> None:
    w = issue_world
    w.receive(w.batch_a, "5")
    draft = w.draft("1")
    saved = issues.save_reference(
        w.ctx().authority,
        draft.pk,
        draft.version,
        purpose="dispense",
        pending_reason="other_writer",
        occurred_at=w.ctx().at,
    )
    assert (saved.version, saved.pending_reason, saved.status) == (2, "other_writer", "draft")
    assert issue_documents() == 0 and not StockMovement.objects.filter(kind="issue").exists()
    stale = code_of(
        lambda: issues.save_reference(
            w.ctx().authority,
            draft.pk,
            1,
            purpose="dispense",
            pending_reason="unknown",
            occurred_at=w.ctx().at,
        )
    )
    assert stale is ErrorCode.VERSION_CONFLICT


# --- the reconciliation mode ---


def test_count_derived_mode_refuses_a_bill_at_issue_time(issue_world: IssueWorld) -> None:
    w = issue_world
    assert issues.current_mode() == "count_derived"
    w.receive(w.batch_a, "5")
    draft = w.draft("1")
    assert code_of(lambda: w.post(draft, book="SYN-BOOK-A", number="12")) is ErrorCode.INVALID_VALUE
    assert_nothing_posted(draft, 1)
    assert BillReference.objects.count() == 0
    outcome = w.post(draft)
    assert outcome.result["mode"] == "count_derived"
    assert outcome.result["reference_state"] == "pending"
    draft.refresh_from_db()
    assert draft.posted_mode == "count_derived"


def test_full_capture_mode_allows_a_bill_at_issue_time(full_capture: IssueWorld) -> None:
    w = full_capture
    w.receive(w.batch_a, "5")
    outcome = w.issue("2", book="SYN-BOOK-A", number="12")
    assert outcome.result["reference_state"] == "linked"
    assert outcome.result["reference"] == "bill SYN-BOOK-A 12"
    assert outcome.result["mode"] == "full_capture"
    draft = IssueDraft.objects.get()
    assert (draft.bill_book, draft.bill_number, draft.pending_reason) == ("SYN-BOOK-A", "12", "")
    assert draft.posted_mode == "full_capture"


def test_full_capture_still_accepts_a_pending_reason(full_capture: IssueWorld) -> None:
    w = full_capture
    w.receive(w.batch_a, "5")
    outcome = w.issue("2", pending="other_writer")
    assert outcome.result["reference_state"] == "pending"
    assert BillReference.objects.count() == 0


def test_only_a_configurer_changes_the_default_mode(issue_world: IssueWorld) -> None:
    w = issue_world
    counter = w.ctx().authority
    assert code_of(
        lambda: issues.set_default_mode(counter, "full_capture", expected_version=1)
    ) is (ErrorCode.FORBIDDEN)
    assert issues.current_mode() == "count_derived"
    poster = w.stock.ctx().authority
    assert code_of(lambda: issues.set_default_mode(poster, "full_capture", expected_version=7)) is (
        ErrorCode.VERSION_CONFLICT
    )
    assert code_of(lambda: issues.set_default_mode(poster, "both", expected_version=1)) is (
        ErrorCode.INVALID_VALUE
    )
    issues.set_default_mode(poster, "full_capture", expected_version=1)
    assert issues.current_mode() == "full_capture"


# --- versions and ownership ---


def test_posting_a_stale_draft_version_is_a_version_conflict(issue_world: IssueWorld) -> None:
    w = issue_world
    w.receive(w.batch_a, "5")
    draft = w.draft("1")
    edited = issues.edit_step1(
        w.ctx().authority, draft.pk, draft.version, item=w.item, conversion=None, quantity="2"
    )
    assert edited.version == 2
    assert code_of(lambda: w.post(draft)) is ErrorCode.VERSION_CONFLICT  # still holds version 1
    assert_nothing_posted(draft, 2)
    assert lots(w.post(edited)) == [("SYN-A", "2.000000")]


def test_editing_step_1_at_a_stale_version_is_a_version_conflict(issue_world: IssueWorld) -> None:
    w = issue_world
    draft = w.draft("1")
    issues.edit_step1(w.ctx().authority, draft.pk, 1, item=w.item, conversion=None, quantity="2")
    stale = code_of(
        lambda: issues.edit_step1(
            w.ctx().authority, draft.pk, 1, item=w.item, conversion=None, quantity="3"
        )
    )
    assert stale is ErrorCode.VERSION_CONFLICT
    draft.refresh_from_db()
    assert (draft.version, draft.quantity_base) == (2, Decimal(2))


def test_another_persons_draft_cannot_be_edited_or_posted(issue_world: IssueWorld) -> None:
    w = issue_world
    w.receive(w.batch_a, "5")
    other = make_counter("syn-counter2", at=w.ctx().at)
    draft = w.draft("1")
    edit = code_of(
        lambda: issues.edit_step1(
            w.ctx(user=other).authority,
            draft.pk,
            draft.version,
            item=w.item,
            conversion=None,
            quantity="3",
        )
    )
    assert edit is ErrorCode.FORBIDDEN
    assert code_of(lambda: w.post(draft, user=other)) is ErrorCode.FORBIDDEN
    abandon = code_of(
        lambda: issues.abandon(w.ctx(user=other).authority, draft.pk, 1, reason="SYN not mine")
    )
    assert abandon is ErrorCode.FORBIDDEN
    assert_nothing_posted(draft, 1)
    draft.refresh_from_db()
    assert draft.quantity_base == Decimal(1) and draft.created_by == w.counter
    assert lots(w.post(draft)) == [("SYN-A", "1.000000")]  # the maker still can


def test_an_abandoned_draft_cannot_be_posted(issue_world: IssueWorld) -> None:
    w = issue_world
    w.receive(w.batch_a, "5")
    draft = w.draft("1")
    assert code_of(lambda: issues.abandon(w.ctx().authority, draft.pk, 1, reason=" ")) is (
        ErrorCode.INVALID_VALUE
    )
    issues.abandon(w.ctx().authority, draft.pk, 1, reason="SYN customer left")
    assert code_of(lambda: w.post(draft, version=2)) is ErrorCode.VERSION_CONFLICT
    assert issue_documents() == 0


def test_a_changed_item_makes_the_old_draft_unpostable(issue_world: IssueWorld) -> None:
    w = issue_world
    w.receive(w.batch_a, "5")
    draft = w.draft("1")
    item = w.item
    item.refresh_from_db()
    catalogue.update_item_identity(
        w.stock.ctx().authority,
        item,
        sku=item.sku,
        display_name=item.display_name + " renamed",
        strength_text=item.strength_text,
        dosage_form=item.dosage_form,
        expected_version=item.version,
    )
    assert code_of(lambda: w.post(draft)) is ErrorCode.VERSION_CONFLICT
    assert_nothing_posted(draft, 1)
    # Saving step 1 again against the changed item makes the draft postable.
    item.refresh_from_db()
    again = issues.edit_step1(
        w.ctx().authority, draft.pk, 1, item=item, conversion=None, quantity="1"
    )
    assert lots(w.post(again)) == [("SYN-A", "1.000000")]


# --- idempotency (T05) ---


def test_posting_twice_under_one_key_replays_and_never_doubles_stock(
    issue_world: IssueWorld,
) -> None:
    w = issue_world
    w.receive(w.batch_a, "5")
    draft = w.draft("2")
    key = uuid.uuid4()
    first = w.post(draft, key=key)
    again = w.post(draft, key=key)
    assert (first.replayed, again.replayed) == (False, True)
    assert again.document_number == first.document_number == "ISS-000001"
    assert again.document_id == first.document_id
    assert dict(again.result) == dict(first.result)
    assert issue_documents() == 1
    assert StockMovement.objects.filter(kind="issue").count() == 1
    assert ledger.on_hand(w.batch_a, w.pharmacy) == Decimal(3)
    assert ledger.verify_projections() == []


def test_the_same_key_with_a_different_body_is_an_idempotency_conflict(
    issue_world: IssueWorld,
) -> None:
    w = issue_world
    w.receive(w.batch_a, "5")
    draft = w.draft("2")
    key = uuid.uuid4()
    w.post(draft, key=key, pending="bill_later")
    other = code_of(lambda: w.post(draft, key=key, pending="unknown"))
    assert other is ErrorCode.IDEMPOTENCY_CONFLICT
    assert issue_documents() == 1
    assert ledger.on_hand(w.batch_a, w.pharmacy) == Decimal(3)
    assert IssueDraft.objects.get().pending_reason == "bill_later"


def test_a_new_key_on_a_posted_draft_names_the_document_and_posts_nothing(
    issue_world: IssueWorld,
) -> None:
    w = issue_world
    w.receive(w.batch_a, "5")
    draft = w.draft("2")
    first = w.post(draft)
    with pytest.raises(ClinicError) as raised:
        w.post(draft, key=uuid.uuid4())
    assert raised.value.code is ErrorCode.VERSION_CONFLICT
    assert first.document_number in raised.value.message
    with pytest.raises(ClinicError) as current:
        w.post(draft, key=uuid.uuid4(), version=2)  # even at the version the posting left
    assert current.value.code is ErrorCode.VERSION_CONFLICT
    assert issue_documents() == 1
    assert ledger.on_hand(w.batch_a, w.pharmacy) == Decimal(3)


# --- no money, no patient ---


def money_rows() -> dict[str, int]:
    return {
        model.__name__: model.objects.count()
        for model in (Journal, JournalLine, Obligation, Settlement, Allocation)
    }


def test_an_issue_has_no_money_effect_and_no_patient_receivable(
    issue_world: IssueWorld,
) -> None:
    w = issue_world
    w.receive(w.batch_a, "5")
    before = money_rows()
    outcome = w.issue("2")
    assert money_rows() == before
    assert outcome.result["financial_effect"] == "none"
    assert outcome.result["patient_receivable"] == "none"
    assert PostedDocument.objects.get(pk=outcome.document_id).classification == "stock"


def test_a_captured_bill_and_a_non_sale_issue_have_no_money_effect_either(
    full_capture: IssueWorld,
) -> None:
    w = full_capture
    w.receive(w.batch_a, "9")
    before = money_rows()
    w.issue("2", book="SYN-BOOK-A", number="1")
    w.issue("1", purpose="other_approved", note="SYN staff first aid", pending="")
    assert money_rows() == before


FORBIDDEN_NAMES = {"patient", "name", "phone", "address", "cnic", "age", "dob", "mobile", "email"}


@pytest.mark.parametrize("model", [IssueDraft, BillReference, BillLine, BillEntryDraft])
def test_the_issuing_tables_have_no_field_for_patient_details(
    model: type[dj_models.Model],
) -> None:
    for field in model._meta.get_fields():
        tokens = set(field.name.lower().split("_"))
        assert not tokens & FORBIDDEN_NAMES, (model.__name__, field.name)
        assert "patient" not in field.name.lower()
    # The check itself does see real names: the other apps do have such fields.
    assert {f.name for f in apps.get_model("clinic_identity", "User")._meta.get_fields()} & {
        "full_name"
    }


# --- capabilities ---


def make_person(name: str, capabilities: list[str], at: datetime) -> User:
    from clinic.identity import services as identity

    user, _ = identity.console_bootstrap(
        f"syn-{name}", f"SYN {name.title()}", capabilities, reason="synthetic S04 test", at=at
    )
    return user


def test_a_maker_without_issue_post_cannot_post_and_the_refusal_is_audited(
    issue_world: IssueWorld,
) -> None:
    w = issue_world
    w.receive(w.batch_a, "5")
    maker = make_person("maker", ["issue.create", "stock.read"], w.ctx().at)
    draft = w.draft("1", user=maker)
    assert code_of(lambda: w.post(draft, user=maker)) is ErrorCode.FORBIDDEN
    denied = AuditEvent.objects.filter(action="issue.post", outcome="denied", actor=maker)
    assert denied.count() == 1
    assert denied.get().change == {"needs": ["issue.post"]}
    assert issue_documents() == 0 and not StockMovement.objects.filter(kind="issue").exists()
    assert ledger.on_hand(w.batch_a, w.pharmacy) == Decimal(5)


def test_a_person_without_issue_create_cannot_start_an_issue(issue_world: IssueWorld) -> None:
    w = issue_world
    reader = make_person("reader", ["catalogue.read", "stock.read", "issue.post"], w.ctx().at)
    assert code_of(lambda: w.draft("1", user=reader)) is ErrorCode.FORBIDDEN
    assert not IssueDraft.objects.exists()


# --- reversal through History ---


def test_reversing_an_issue_restores_the_same_layers_and_blocks_its_receipt_meanwhile(
    issue_world: IssueWorld,
) -> None:
    w = issue_world
    first_receipt = w.receive(w.batch_a, "2")
    w.receive(w.batch_a, "3")
    outcome = w.issue("4")
    layers = list(StockLayer.objects.filter(batch=w.batch_a).order_by("origin_sequence"))
    assert [layer.remaining for layer in layers] == [Decimal(0), Decimal(1)]
    assert ledger.verify_projections() == []

    ctx = w.stock.ctx()
    blocked = code_of(
        lambda: reverse_document(
            ctx, key=uuid.uuid4(), document_id=first_receipt.document_id, reason="SYN mistake"
        )
    )
    assert blocked is ErrorCode.DEPENDENT_POSTINGS
    assert ledger.verify_projections() == []

    reverse_document(ctx, key=uuid.uuid4(), document_id=outcome.document_id, reason="SYN mistake")
    assert ledger.on_hand(w.batch_a, w.pharmacy) == Decimal(5)
    for layer in layers:
        layer.refresh_from_db()
    assert [layer.remaining for layer in layers] == [Decimal(2), Decimal(3)]
    assert PostedDocument.objects.get(pk=outcome.document_id).status == "reversed"
    assert ledger.verify_projections() == []

    # The receipt is no longer relied on, so it can now be reversed.
    reverse_document(
        ctx, key=uuid.uuid4(), document_id=first_receipt.document_id, reason="SYN mistake"
    )
    assert ledger.on_hand(w.batch_a, w.pharmacy) == Decimal(3)
    assert ledger.verify_projections() == []


def test_a_reversed_issue_can_be_issued_again_from_the_restored_stock(
    issue_world: IssueWorld,
) -> None:
    w = issue_world
    w.receive(w.batch_a, "3")
    outcome = w.issue("3")
    assert ledger.on_hand(w.batch_a, w.pharmacy) == Decimal(0)
    reverse_document(
        w.stock.ctx(), key=uuid.uuid4(), document_id=outcome.document_id, reason="SYN mistake"
    )
    assert lots(w.issue("3")) == [("SYN-A", "3.000000")]
    assert ledger.verify_projections() == []


def test_a_person_without_stock_reverse_cannot_reverse_an_issue(issue_world: IssueWorld) -> None:
    w = issue_world
    w.receive(w.batch_a, "3")
    outcome = w.issue("1")
    forbidden = code_of(
        lambda: reverse_document(
            w.ctx(), key=uuid.uuid4(), document_id=outcome.document_id, reason="SYN mistake"
        )
    )
    assert forbidden is ErrorCode.FORBIDDEN
    assert ledger.on_hand(w.batch_a, w.pharmacy) == Decimal(2)


# --- when it happened ---


def test_a_time_in_the_future_is_refused(issue_world: IssueWorld, frozen_clock: Clock) -> None:
    w = issue_world
    w.receive(w.batch_a, "3")
    draft = w.draft("1")
    future = datetime(2026, 11, 3, 9, 0, 1, tzinfo=UTC)
    assert code_of(lambda: post_raw(w, draft, pending="unknown", occurred_at=future)) is (
        ErrorCode.INVALID_VALUE
    )
    naive = datetime(2026, 11, 3, 8, 0)  # noqa: DTZ001 - the point is the missing zone
    assert code_of(lambda: post_raw(w, draft, pending="unknown", occurred_at=naive)) is (
        ErrorCode.INVALID_VALUE
    )
    assert_nothing_posted(draft, 1)


def test_an_earlier_time_is_kept_on_the_draft_and_the_document(issue_world: IssueWorld) -> None:
    w = issue_world
    w.receive(w.batch_a, "3")
    earlier = datetime(2026, 11, 3, 7, 15, tzinfo=UTC)
    draft = w.draft("1")
    outcome = post_raw(w, draft, pending="unknown", occurred_at=earlier)
    draft.refresh_from_db()
    assert draft.occurred_at == earlier
    document = PostedDocument.objects.get(pk=outcome.document_id)
    assert document.occurred_at == earlier
    assert document.posted_at == datetime(2026, 11, 3, 9, 0, tzinfo=UTC)


def test_the_time_defaults_to_now(issue_world: IssueWorld) -> None:
    w = issue_world
    w.receive(w.batch_a, "3")
    outcome = w.issue("1")
    assert PostedDocument.objects.get(pk=outcome.document_id).occurred_at == datetime(
        2026, 11, 3, 9, 0, tzinfo=UTC
    )


# --- count gate ---


def test_an_item_being_counted_cannot_be_issued(issue_world: IssueWorld) -> None:
    w = issue_world
    w.receive(w.batch_a, "5")
    scope = StockScope.objects.get(item=w.item, location=w.pharmacy)
    StockScope.objects.filter(pk=scope.pk).update(gate_reference=uuid.uuid4())
    draft = w.draft("1")
    assert code_of(lambda: w.post(draft)) is ErrorCode.COUNT_IN_PROGRESS
    assert_nothing_posted(draft, 1)
    StockScope.objects.filter(pk=scope.pk).update(gate_reference=None)
    assert lots(w.post(draft)) == [("SYN-A", "1.000000")]
