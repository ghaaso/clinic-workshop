"""The bill reference registry: bill-book entries, capture at issue time, links and guards (S04).

A bill reference is a link to a bill as written, never proof of stock entry or cash receipt and
never derived from stock. Expected values are written out by hand. Everything is synthetic.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import date
from decimal import Decimal
from functools import partial
from typing import Any

import pytest
from django.db import IntegrityError, ProgrammingError, connection, transaction

from clinic.catalogue import services as catalogue
from clinic.catalogue.models import Item
from clinic.finance.models import Allocation, Journal, JournalLine, Obligation, Settlement
from clinic.identity import services as identity
from clinic.inventory import ledger
from clinic.inventory import services as inventory
from clinic.inventory.models import Batch, StockMovement
from clinic.issuing import issues, pending, references
from clinic.issuing.models import (
    BillEntryDraft,
    BillEntryDraftLine,
    BillLine,
    BillReference,
    IssueBillLink,
    IssueDraft,
)
from clinic.issuing.testing import IssueWorld, make_counter
from clinic.operations.kernel import Outcome, force_deferred_checks
from clinic.operations.models import AuditEvent, PostedDocument
from clinic.operations.reversal import reverse_document
from clinic.operations.testing import random_tag
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db

BOOK = "SYN-BOOK-A"


def code_of(call: Callable[[], object]) -> ErrorCode:
    with pytest.raises(ClinicError) as raised:
        call()
    return raised.value.code


def money_rows() -> dict[str, int]:
    return {
        model.__name__: model.objects.count()
        for model in (Journal, JournalLine, Obligation, Settlement, Allocation)
    }


def second_item(w: IssueWorld, quantity: str = "20") -> tuple[Item, Batch]:
    """SYN Ibuprofen: another medicine with its own stock at the pharmacy."""
    authority = w.stock.ctx().authority
    item = catalogue.create_item(
        authority,
        sku=f"SYN-{random_tag(8)}",
        display_name=f"SYN Ibuprofen {random_tag(6)}",
        strength_text="200 mg",
        dosage_form="tablet",
        base_unit="tablet",
        quantum="1",
        pack_label="strip",
        units_per_pack="10",
        effective_from=date(2026, 1, 1),
    )
    batch = inventory.register_batch(
        authority, item, lot="SYN-I1", expiry_date=date(2027, 9, 30), expiry_precision="day"
    )
    w.receive(batch, quantity)
    return item, batch


def issue_of(
    w: IssueWorld,
    item: Item,
    quantity: str,
    *,
    book: str = "",
    number: str = "",
    pending_reason: str = "bill_later",
    purpose: str = "dispense",
    note: str = "",
) -> Outcome:
    ctx = w.ctx()
    draft = issues.start(ctx.authority, item=item, conversion=None, quantity=quantity)
    return issues.post(
        ctx,
        key=uuid.uuid4(),
        draft_id=draft.pk,
        version=draft.version,
        purpose=purpose,
        purpose_note=note,
        bill_book=book,
        bill_number=number,
        pending_reason="" if (book or number) else pending_reason,
    )


def issue_row(outcome: Outcome) -> IssueDraft:
    return IssueDraft.objects.get(posted_document_id=outcome.document_id)


def reverse(w: IssueWorld, outcome: Outcome) -> Outcome:
    return reverse_document(
        w.stock.ctx(), key=uuid.uuid4(), document_id=outcome.document_id, reason="SYN mistake"
    )


def issue_documents() -> int:
    return PostedDocument.objects.filter(doc_type="issue", purpose="post").count()


# --- a bill-book entry ---


def test_a_bill_book_entry_records_one_bill_with_lines_and_no_stock_or_money_effect(
    issue_world: IssueWorld,
) -> None:
    w = issue_world
    w.receive(w.batch_a, "5")
    movements, money = StockMovement.objects.count(), money_rows()
    entry = w.bill_entry(page="14", lines=[(w.item, "2")])
    outcome = w.record(entry)
    assert outcome.document_number == "BIL-000001"
    assert outcome.result["stock_effect"] == "none"
    assert outcome.result["financial_effect"] == "none"
    assert outcome.result["lines"] == 1
    assert outcome.result["mode"] == "count_derived"
    assert outcome.result["linked_issue"] == ""
    assert outcome.result["bill"] == "SYN-BOOK-A SYN-0001"
    assert outcome.result["bill_type"] == "ordinary"

    document = PostedDocument.objects.get(pk=outcome.document_id)
    assert (document.doc_type, document.classification) == ("bill_entry", "stock")
    assert document.source_date == date(2026, 11, 3)
    bill = BillReference.objects.get()
    assert (bill.source_type, bill.book, bill.number, bill.page) == (
        "bill_book",
        "SYN-BOOK-A",
        "SYN-0001",
        "14",
    )
    assert (bill.bill_date, bill.bill_type) == (date(2026, 11, 3), "ordinary")
    assert (bill.mode, bill.captured_at_issue) == ("count_derived", False)
    assert (bill.document, bill.recorded_by) == (document, w.counter)
    line = BillLine.objects.get()
    assert (line.bill, line.line_no, line.item, line.quantity) == (bill, 1, w.item, Decimal(2))
    entry.refresh_from_db()
    assert (entry.status, entry.posted_document) == ("posted", document)
    assert StockMovement.objects.count() == movements
    assert money_rows() == money
    assert not IssueBillLink.objects.exists()
    assert ledger.on_hand(w.batch_a, w.pharmacy) == Decimal(5)
    assert ledger.verify_projections() == []


def test_the_recorded_mode_is_the_clinic_mode_at_that_time(issue_world: IssueWorld) -> None:
    w = issue_world
    w.record(w.bill_entry(number="1"))
    issues.set_default_mode(w.stock.ctx().authority, "full_capture", expected_version=1)
    w.record(w.bill_entry(number="2"))
    modes = dict(BillReference.objects.values_list("number", "mode"))
    assert modes == {"1": "count_derived", "2": "full_capture"}


def test_bill_lines_are_kept_in_base_units(issue_world: IssueWorld) -> None:
    w = issue_world
    other, _ = second_item(w)
    authority = w.ctx().authority
    entry = references.start_entry(
        authority, source_type="bill_book", book=BOOK, page="", number="SYN-0002"
    )
    entry = references.set_details(
        authority, entry.pk, entry.version, bill_date=date(2026, 11, 2), bill_type="ordinary"
    )
    strip = w.item.conversions.get(unit_label="strip")
    references.add_entry_line(
        authority, entry.pk, entry.version, item=w.item, conversion=strip, quantity="2"
    )
    entry.refresh_from_db()
    references.add_entry_line(
        authority, entry.pk, entry.version, item=other, conversion=None, quantity="7"
    )
    outcome = w.record(entry)
    assert outcome.result["lines"] == 2
    first, second = BillLine.objects.order_by("line_no")
    assert (first.line_no, first.item, first.entered_quantity, first.quantity) == (
        1,
        w.item,
        Decimal(2),
        Decimal(20),
    )
    assert first.conversion == strip
    assert (second.line_no, second.item, second.quantity) == (2, other, Decimal(7))
    assert BillReference.objects.get().bill_date == date(2026, 11, 2)


def test_an_entry_without_date_type_or_lines_is_not_recorded(issue_world: IssueWorld) -> None:
    w = issue_world
    authority = w.ctx().authority
    entry = references.start_entry(
        authority, source_type="bill_book", book=BOOK, page="", number="SYN-0003"
    )
    assert code_of(lambda: w.record(entry)) is ErrorCode.INVALID_VALUE
    entry = references.set_details(
        authority, entry.pk, entry.version, bill_date=date(2026, 11, 3), bill_type="ordinary"
    )
    assert code_of(lambda: w.record(entry)) is ErrorCode.INVALID_VALUE  # still no line
    assert not BillReference.objects.exists()
    assert not PostedDocument.objects.filter(doc_type="bill_entry").exists()


def test_another_source_type_may_use_the_same_book_and_number(issue_world: IssueWorld) -> None:
    w = issue_world
    w.record(w.bill_entry())
    authority = w.ctx().authority
    entry = references.start_entry(
        authority, source_type="external", book=BOOK, page="", number="SYN-0001"
    )
    entry = references.set_details(
        authority, entry.pk, entry.version, bill_date=date(2026, 11, 3), bill_type="ordinary"
    )
    references.add_entry_line(
        authority, entry.pk, entry.version, item=w.item, conversion=None, quantity="1"
    )
    w.record(entry)
    assert sorted(BillReference.objects.values_list("source_type", flat=True)) == [
        "bill_book",
        "external",
    ]


# --- one bill, once ---


@pytest.mark.parametrize(
    ("book", "number"),
    [
        ("syn book a", "syn 0001"),
        ("Syn_Book_A", "SYN0001"),
        ("  SYN-BOOK-A ", "syn-0001"),
        ("SYNBOOKA", "s.y.n/0001"),
    ],
)
def test_the_same_bill_cannot_be_recorded_twice_ignoring_case_spacing_and_punctuation(
    issue_world: IssueWorld, book: str, number: str
) -> None:
    w = issue_world
    first = w.record(w.bill_entry())
    with pytest.raises(ClinicError) as raised:
        w.bill_entry(book=book, number=number)
    assert raised.value.code is ErrorCode.VERSION_CONFLICT
    assert first.document_number in raised.value.message
    assert BillReference.objects.count() == 1


def test_two_entries_started_before_either_is_recorded_cannot_both_be_recorded(
    issue_world: IssueWorld,
) -> None:
    w = issue_world
    one = w.bill_entry()
    two = w.bill_entry(book="syn book a", number="syn 0001")  # allowed while none is recorded
    w.record(one)
    assert code_of(lambda: w.record(two)) is ErrorCode.VERSION_CONFLICT
    assert BillReference.objects.count() == 1
    two.refresh_from_db()
    assert two.status == "draft"


def test_editing_an_entry_into_a_recorded_bill_is_refused(issue_world: IssueWorld) -> None:
    w = issue_world
    w.record(w.bill_entry())
    draft = w.bill_entry(number="SYN-0002")
    clash = code_of(
        lambda: references.edit_source(
            w.ctx().authority,
            draft.pk,
            draft.version,
            source_type="bill_book",
            book="syn book a",
            page="",
            number="syn0001",
        )
    )
    assert clash is ErrorCode.VERSION_CONFLICT


def test_after_the_first_entry_is_reversed_the_bill_can_be_recorded_again(
    issue_world: IssueWorld,
) -> None:
    w = issue_world
    first = w.record(w.bill_entry())
    reverse(w, first)
    assert not references.alive_bills().exists()
    assert references.find_recorded("bill_book", BOOK, "SYN-0001") is None
    second = w.record(w.bill_entry())
    assert second.document_number != first.document_number
    assert BillReference.objects.count() == 2  # the first stays as history, void
    alive = references.alive_bills().get()
    assert alive.document_id == second.document_id


# --- missing-medicine bills ---


def test_a_missing_medicine_bill_is_recorded_with_its_type(issue_world: IssueWorld) -> None:
    w = issue_world
    outcome = w.record(
        w.bill_entry(
            book="SYN-BOOK-M", number="9", bill_type="missing_medicine", lines=[(w.item, "5")]
        )
    )
    assert outcome.result["bill_type"] == "missing_medicine"
    bill = BillReference.objects.get()
    assert (bill.bill_type, bill.captured_at_issue, bill.mode) == (
        "missing_medicine",
        False,
        "count_derived",
    )


def test_a_missing_medicine_bill_cannot_be_entered_for_an_issue(full_capture: IssueWorld) -> None:
    w = full_capture
    w.receive(w.batch_a, "5")
    issue = issue_row(issue_of(w, w.item, "2"))
    code = code_of(
        lambda: w.bill_entry(
            book="SYN-BOOK-M",
            number="9",
            bill_type="missing_medicine",
            lines=[(w.item, "2")],
            for_issue=issue,
        )
    )
    assert code is ErrorCode.INVALID_VALUE
    assert not BillReference.objects.exists()


def test_an_issue_cannot_capture_a_missing_medicine_bill(full_capture: IssueWorld) -> None:
    w = full_capture
    w.receive(w.batch_a, "5")
    w.record(
        w.bill_entry(
            book="SYN-BOOK-M", number="9", bill_type="missing_medicine", lines=[(w.item, "5")]
        )
    )
    before = issue_documents()
    code = code_of(lambda: issue_of(w, w.item, "2", book="SYN-BOOK-M", number="9"))
    assert code is ErrorCode.INVALID_VALUE
    assert issue_documents() == before
    assert not IssueBillLink.objects.exists()
    assert ledger.on_hand(w.batch_a, w.pharmacy) == Decimal(5)


# --- captured at issue time (full capture) ---


def test_an_issue_with_a_new_bill_captures_it_and_links_its_line(full_capture: IssueWorld) -> None:
    w = full_capture
    w.receive(w.batch_a, "9")
    money = money_rows()
    outcome = w.issue("3", book=BOOK, number="12")
    bill = BillReference.objects.get()
    assert (bill.source_type, bill.book, bill.number, bill.page) == ("bill_book", BOOK, "12", "")
    assert (bill.bill_type, bill.captured_at_issue, bill.mode) == ("ordinary", True, "full_capture")
    assert bill.document_id == outcome.document_id  # recorded under the issue's own document
    assert bill.bill_date == date(2026, 11, 3)
    line = BillLine.objects.get()
    assert (line.bill, line.line_no, line.item, line.quantity) == (bill, 1, w.item, Decimal(3))
    link = IssueBillLink.objects.get()
    assert (link.bill_line, link.quantity, link.document_id) == (
        line,
        Decimal(3),
        outcome.document_id,
    )
    assert link.issue == issue_row(outcome)
    assert references.is_linked(link.issue)
    assert pending.pending_issues().count() == 0
    assert money_rows() == money
    assert not PostedDocument.objects.filter(doc_type="bill_entry").exists()


def test_a_second_issue_of_another_medicine_on_the_same_bill_adds_line_two(
    full_capture: IssueWorld,
) -> None:
    w = full_capture
    w.receive(w.batch_a, "9")
    other, _ = second_item(w)
    first = w.issue("3", book=BOOK, number="12")
    second = issue_of(w, other, "4", book="syn-book-a", number=" 12 ")
    bill = BillReference.objects.get()  # still one bill
    assert bill.document_id == first.document_id
    lines = list(BillLine.objects.order_by("line_no"))
    assert [(ln.line_no, ln.item_id, ln.quantity) for ln in lines] == [
        (1, w.item.pk, Decimal(3)),
        (2, other.pk, Decimal(4)),
    ]
    assert lines[1].document_id == second.document_id
    links = {link.issue_id: link for link in IssueBillLink.objects.all()}
    assert links[issue_row(second).pk].bill_line == lines[1]
    assert links[issue_row(first).pk].bill_line == lines[0]
    assert pending.pending_issues().count() == 0


def test_a_third_issue_of_an_item_whose_bill_line_is_fully_linked_is_refused(
    full_capture: IssueWorld,
) -> None:
    w = full_capture
    w.receive(w.batch_a, "9")
    other, _ = second_item(w)
    w.issue("3", book=BOOK, number="12")
    issue_of(w, other, "4", book=BOOK, number="12")
    before_stock = ledger.on_hand(w.batch_a, w.pharmacy)
    documents = issue_documents()
    assert code_of(lambda: w.issue("1", book=BOOK, number="12")) is ErrorCode.INVALID_VALUE
    assert issue_documents() == documents
    assert ledger.on_hand(w.batch_a, w.pharmacy) == before_stock
    assert BillLine.objects.count() == 2 and IssueBillLink.objects.count() == 2
    assert ledger.verify_projections() == []


def test_an_issue_links_to_a_recorded_line_with_enough_quantity_left(
    full_capture: IssueWorld,
) -> None:
    w = full_capture
    w.receive(w.batch_a, "9")
    w.record(w.bill_entry(number="20", lines=[(w.item, "5")]))
    recorded = BillLine.objects.get()
    first = w.issue("3", book=BOOK, number="20")
    second = w.issue("2", book=BOOK, number="20")
    assert BillReference.objects.count() == 1 and BillLine.objects.count() == 1
    assert {link.bill_line_id for link in IssueBillLink.objects.all()} == {recorded.pk}
    assert sorted(link.quantity for link in IssueBillLink.objects.all()) == [Decimal(2), Decimal(3)]
    assert references.linked_quantity(recorded) == Decimal(5)
    assert not BillReference.objects.get().captured_at_issue
    assert code_of(lambda: w.issue("1", book=BOOK, number="20")) is ErrorCode.INVALID_VALUE
    assert references.linked_quantity(recorded) == Decimal(5)
    assert first.result["reference_state"] == second.result["reference_state"] == "linked"


def test_an_issue_naming_a_bill_recorded_without_its_medicine_is_refused(
    full_capture: IssueWorld,
) -> None:
    w = full_capture
    w.receive(w.batch_a, "9")
    other, _ = second_item(w)
    w.record(w.bill_entry(number="21", lines=[(other, "5")]))
    assert code_of(lambda: w.issue("1", book=BOOK, number="21")) is ErrorCode.INVALID_VALUE
    assert BillLine.objects.count() == 1 and not IssueBillLink.objects.exists()
    assert issue_documents() == 0  # the other item's receipt is not an issue


def test_a_bill_needs_letters_or_digits_in_book_and_number(full_capture: IssueWorld) -> None:
    w = full_capture
    w.receive(w.batch_a, "9")
    assert code_of(lambda: w.issue("1", book="---", number="12")) is ErrorCode.INVALID_VALUE
    assert code_of(lambda: w.issue("1", book=BOOK, number="...")) is ErrorCode.INVALID_VALUE
    assert not BillReference.objects.exists() and issue_documents() == 0


# --- reversal and what is alive ---


def test_a_bill_entry_that_an_issue_links_to_cannot_be_reversed_before_the_issue(
    full_capture: IssueWorld,
) -> None:
    w = full_capture
    w.receive(w.batch_a, "9")
    entry = w.record(w.bill_entry(number="20", lines=[(w.item, "5")]))
    issued = w.issue("3", book=BOOK, number="20")
    assert code_of(lambda: reverse(w, entry)) is ErrorCode.DEPENDENT_POSTINGS
    assert references.alive_bills().count() == 1
    reverse(w, issued)
    assert ledger.on_hand(w.batch_a, w.pharmacy) == Decimal(9)
    assert references.alive_links().count() == 0  # the issue is gone, so is its link
    assert references.alive_lines().count() == 1
    reverse(w, entry)
    assert references.alive_bills().count() == 0 and references.alive_lines().count() == 0
    assert BillReference.objects.count() == 1 and BillLine.objects.count() == 1  # history stays
    assert ledger.verify_projections() == []


def test_reversing_an_issue_voids_the_bill_lines_and_links_it_captured(
    full_capture: IssueWorld,
) -> None:
    w = full_capture
    w.receive(w.batch_a, "9")
    issued = w.issue("3", book=BOOK, number="12")
    assert (references.alive_bills().count(), references.alive_lines().count()) == (1, 1)
    assert references.alive_links().count() == 1
    reverse(w, issued)
    assert references.alive_bills().count() == 0
    assert references.alive_lines().count() == 0
    assert references.alive_links().count() == 0
    assert (BillReference.objects.count(), BillLine.objects.count()) == (1, 1)
    assert IssueBillLink.objects.count() == 1
    assert pending.pending_issues().count() == 0  # a reversed issue is not pending either
    # The bill can be captured again, as a new bill, by a new issue.
    again = w.issue("3", book=BOOK, number="12")
    assert BillReference.objects.count() == 2
    assert references.alive_bills().get().document_id == again.document_id


def test_the_issue_that_captured_a_bill_cannot_be_reversed_while_a_later_issue_adds_to_it(
    full_capture: IssueWorld,
) -> None:
    w = full_capture
    w.receive(w.batch_a, "9")
    other, _ = second_item(w)
    first = w.issue("3", book=BOOK, number="12")
    second = issue_of(w, other, "4", book=BOOK, number="12")
    assert code_of(lambda: reverse(w, first)) is ErrorCode.DEPENDENT_POSTINGS
    reverse(w, second)
    assert references.alive_bills().count() == 1
    assert [ln.line_no for ln in references.alive_lines()] == [1]
    assert references.alive_links().count() == 1
    reverse(w, first)
    assert references.alive_bills().count() == 0
    assert ledger.verify_projections() == []


# --- a pending issue, then its bill ---


def test_a_bill_entry_for_a_pending_issue_links_it_and_clears_the_queue(
    full_capture: IssueWorld,
) -> None:
    w = full_capture
    w.receive(w.batch_a, "9")
    issued = w.issue("3", pending="other_writer")
    issue = issue_row(issued)
    assert list(pending.pending_issues()) == [issue]
    entry = w.bill_entry(number="30", lines=[(w.item, "5")], for_issue=issue)
    assert entry.for_issue == issue
    recorded = w.record(entry)
    assert recorded.result["linked_issue"] == issued.document_number
    assert recorded.result["mode"] == "full_capture"
    link = IssueBillLink.objects.get()
    assert (link.issue, link.quantity, link.document_id) == (
        issue,
        Decimal(3),
        recorded.document_id,
    )
    assert link.bill_line.quantity == Decimal(5)  # the bill's line is bigger than the issue
    assert references.is_linked(issue)
    assert pending.pending_issues().count() == 0
    assert BillReference.objects.get().captured_at_issue is False
    # The entry that linked the issue relies on it: the issue is reversed after the entry.
    assert code_of(lambda: reverse(w, issued)) is ErrorCode.DEPENDENT_POSTINGS
    reverse(w, recorded)  # the link goes with the entry: the issue waits for a bill again
    assert references.alive_links().count() == 0
    assert list(pending.pending_issues()) == [issue]
    reverse(w, issued)
    assert pending.pending_issues().count() == 0
    assert ledger.verify_projections() == []


def test_the_exact_quantity_on_the_bill_is_enough(full_capture: IssueWorld) -> None:
    w = full_capture
    w.receive(w.batch_a, "9")
    issue = issue_row(w.issue("3"))
    w.record(w.bill_entry(number="31", lines=[(w.item, "3")], for_issue=issue))
    assert pending.pending_issues().count() == 0


def test_in_count_derived_mode_an_issue_before_the_first_count_takes_its_bill(
    issue_world: IssueWorld,
) -> None:
    """Changed expectation (root gate PQ-02, D04-32): an entry for a count-derived issue was
    refused here. With no count of the medicine its movement lies in no S05 period and nothing
    would release it, so it now takes its bill like a full-capture issue; one inside a period is
    still refused (``test_period_mode_posting.py``)."""
    w = issue_world
    w.receive(w.batch_a, "9")
    issue = issue_row(w.issue("3"))
    # A period bill recorded independently still leaves the issue pending.
    w.record(w.bill_entry(number="32", lines=[(w.item, "3")]))
    assert list(pending.pending_issues()) == [issue]
    assert not IssueBillLink.objects.exists()
    w.record(w.bill_entry(number="33", lines=[(w.item, "3")], for_issue=issue))
    assert IssueBillLink.objects.count() == 1
    assert pending.pending_issues().count() == 0


def test_a_non_sale_issue_cannot_be_the_target_of_a_bill_entry(full_capture: IssueWorld) -> None:
    w = full_capture
    w.receive(w.batch_a, "9")
    issue = issue_row(
        issue_of(w, w.item, "1", purpose="clinic_use", note="SYN clinic", pending_reason="")
    )
    assert issue.pending_reason == "non_sale"
    assert code_of(lambda: w.bill_entry(for_issue=issue)) is ErrorCode.INVALID_VALUE


def test_the_bill_must_hold_the_issued_medicine_in_at_least_the_issued_quantity(
    full_capture: IssueWorld,
) -> None:
    w = full_capture
    w.receive(w.batch_a, "9")
    other, _ = second_item(w)
    issue = issue_row(w.issue("3"))
    small = w.bill_entry(number="33", lines=[(w.item, "2")], for_issue=issue)
    assert code_of(lambda: w.record(small)) is ErrorCode.INVALID_VALUE
    wrong = w.bill_entry(number="34", lines=[(other, "3")], for_issue=issue)
    assert code_of(lambda: w.record(wrong)) is ErrorCode.INVALID_VALUE
    assert not BillReference.objects.exists() and not BillLine.objects.exists()
    assert not PostedDocument.objects.filter(doc_type="bill_entry").exists()
    small.refresh_from_db()
    assert small.status == "draft"
    assert list(pending.pending_issues()) == [issue]
    # The same entry corrected to a big enough line records.
    ok = w.bill_entry(number="35", lines=[(w.item, "3"), (other, "1")], for_issue=issue)
    w.record(ok)
    assert pending.pending_issues().count() == 0


def test_a_second_entry_for_the_same_issue_is_refused(full_capture: IssueWorld) -> None:
    w = full_capture
    w.receive(w.batch_a, "9")
    issue = issue_row(w.issue("3"))
    both_started = w.bill_entry(number="36", lines=[(w.item, "3")], for_issue=issue)
    w.record(w.bill_entry(number="37", lines=[(w.item, "3")], for_issue=issue))
    # A new entry cannot be started, and one started earlier cannot be recorded.
    assert code_of(lambda: w.bill_entry(number="38", for_issue=issue)) is ErrorCode.VERSION_CONFLICT
    assert code_of(lambda: w.record(both_started)) is ErrorCode.VERSION_CONFLICT
    assert BillReference.objects.count() == 1 and IssueBillLink.objects.count() == 1


def test_only_a_posted_unreversed_issue_can_be_the_target(full_capture: IssueWorld) -> None:
    w = full_capture
    w.receive(w.batch_a, "9")
    unposted = w.draft("1")
    assert code_of(lambda: w.bill_entry(for_issue=unposted)) is ErrorCode.FORBIDDEN
    issued = w.issue("1")
    reverse(w, issued)
    assert code_of(lambda: w.bill_entry(for_issue=issue_row(issued))) is ErrorCode.FORBIDDEN


# --- entry drafts: validation and ownership ---


def test_a_bill_date_in_the_future_is_refused(issue_world: IssueWorld) -> None:
    w = issue_world
    authority = w.ctx().authority
    entry = references.start_entry(
        authority, source_type="bill_book", book=BOOK, page="", number="40"
    )
    for bad in (date(2026, 11, 4), date(2027, 1, 1)):
        assert (
            code_of(
                partial(
                    references.set_details,
                    authority,
                    entry.pk,
                    entry.version,
                    bill_date=bad,
                    bill_type="ordinary",
                )
            )
            is ErrorCode.INVALID_VALUE
        )
    ok = references.set_details(
        authority, entry.pk, entry.version, bill_date=date(2026, 11, 3), bill_type="ordinary"
    )
    assert ok.bill_date == date(2026, 11, 3)
    assert (
        code_of(
            lambda: references.set_details(
                authority, entry.pk, ok.version, bill_date=date(2026, 11, 3), bill_type="priced"
            )
        )
        is ErrorCode.INVALID_VALUE
    )


def test_a_medicine_twice_or_a_non_positive_quantity_on_a_bill_is_refused(
    issue_world: IssueWorld,
) -> None:
    w = issue_world
    authority = w.ctx().authority
    entry = w.bill_entry(number="41", lines=[(w.item, "2")])
    other, _ = second_item(w)

    def add(item: Item, quantity: str) -> BillEntryDraftLine:
        entry.refresh_from_db()
        return references.add_entry_line(
            authority, entry.pk, entry.version, item=item, conversion=None, quantity=quantity
        )

    assert code_of(lambda: add(w.item, "1")) is ErrorCode.INVALID_VALUE
    for bad in ("0", "-1", "0.5", "x"):
        assert code_of(partial(add, other, bad)) in (
            ErrorCode.INVALID_VALUE,
            ErrorCode.UNIT_PRECISION,
        )
    assert entry.lines.count() == 1
    add(other, "1")
    assert entry.lines.count() == 2


def test_entry_lines_are_removed_only_from_the_makers_own_draft(issue_world: IssueWorld) -> None:
    w = issue_world
    stranger = make_counter("syn-counter2", at=w.ctx().at)
    entry = w.bill_entry(number="42", lines=[(w.item, "2")])
    line = entry.lines.get()
    mine = w.ctx().authority
    theirs = w.ctx(user=stranger).authority
    entry.refresh_from_db()
    assert (
        code_of(
            lambda: references.remove_entry_line(theirs, entry.pk, entry.version, line_id=line.pk)
        )
        is ErrorCode.FORBIDDEN
    )
    assert (
        code_of(
            lambda: references.remove_entry_line(
                mine, entry.pk, entry.version, line_id=line.pk + 999
            )
        )
        is ErrorCode.FORBIDDEN
    )
    assert entry.lines.count() == 1
    references.remove_entry_line(mine, entry.pk, entry.version, line_id=line.pk)
    assert entry.lines.count() == 0
    entry.refresh_from_db()
    assert code_of(lambda: w.record(entry)) is ErrorCode.INVALID_VALUE  # no line left


def test_another_persons_entry_draft_cannot_be_changed_or_recorded(
    issue_world: IssueWorld,
) -> None:
    w = issue_world
    stranger = make_counter("syn-counter2", at=w.ctx().at)
    theirs = w.ctx(user=stranger).authority
    entry = w.bill_entry(number="43", lines=[(w.item, "2")])
    entry.refresh_from_db()
    version = entry.version
    assert (
        code_of(
            lambda: references.edit_source(
                theirs, entry.pk, version, source_type="bill_book", book=BOOK, page="", number="44"
            )
        )
        is ErrorCode.FORBIDDEN
    )
    assert (
        code_of(
            lambda: references.set_details(
                theirs, entry.pk, version, bill_date=date(2026, 11, 3), bill_type="ordinary"
            )
        )
        is ErrorCode.FORBIDDEN
    )
    assert (
        code_of(
            lambda: references.add_entry_line(
                theirs, entry.pk, version, item=w.item, conversion=None, quantity="1"
            )
        )
        is ErrorCode.FORBIDDEN
    )
    assert (
        code_of(lambda: references.abandon_entry(theirs, entry.pk, version, reason="SYN not mine"))
        is ErrorCode.FORBIDDEN
    )
    assert code_of(lambda: w.record(entry, user=stranger)) is ErrorCode.FORBIDDEN
    assert not BillReference.objects.exists()
    entry.refresh_from_db()
    assert (entry.status, entry.version, entry.number) == ("draft", version, "43")
    w.record(entry)  # the maker can
    assert BillReference.objects.count() == 1


def test_an_entry_source_needs_a_listed_type_and_a_readable_book_and_number(
    issue_world: IssueWorld,
) -> None:
    w = issue_world
    authority = w.ctx().authority

    def start(source: str = "bill_book", book: str = BOOK, number: str = "50") -> object:
        return references.start_entry(
            authority, source_type=source, book=book, page="", number=number
        )

    assert code_of(lambda: start(source="pos")) is ErrorCode.INVALID_VALUE
    assert code_of(lambda: start(book="--")) is ErrorCode.INVALID_VALUE
    assert code_of(lambda: start(number=" ")) is ErrorCode.INVALID_VALUE
    assert not BillEntryDraft.objects.exists()


def test_recording_needs_reference_record_and_a_refusal_is_audited(
    issue_world: IssueWorld,
) -> None:
    w = issue_world
    entry = w.bill_entry(number="51")
    entry.refresh_from_db()
    issuer, _ = identity.console_bootstrap(
        "syn-issuer",
        "SYN Issuer",
        ["issue.create", "stock.read"],
        reason="synthetic",
        at=w.ctx().at,
    )
    assert code_of(lambda: w.record(entry, user=issuer)) is ErrorCode.FORBIDDEN
    denied = AuditEvent.objects.filter(
        action="reference.record_bill", outcome="denied", actor=issuer
    )
    assert denied.count() == 1
    assert code_of(lambda: w.bill_entry(user=issuer, number="52")) is ErrorCode.FORBIDDEN
    assert not BillReference.objects.exists()


def test_recording_twice_replays_and_a_new_key_on_a_recorded_entry_conflicts(
    issue_world: IssueWorld,
) -> None:
    w = issue_world
    entry = w.bill_entry(number="53")
    key = uuid.uuid4()
    first = w.record(entry, key=key)
    again = references.record(
        w.ctx(), key=key, draft_id=entry.pk, version=entry.version
    )  # the version the first call saw, same body
    assert (first.replayed, again.replayed) == (False, True)
    assert again.document_number == first.document_number
    assert (
        code_of(
            lambda: references.record(
                w.ctx(), key=uuid.uuid4(), draft_id=entry.pk, version=entry.version
            )
        )
        is ErrorCode.VERSION_CONFLICT
    )
    assert BillReference.objects.count() == 1 and BillLine.objects.count() == 1


# --- database guards, as the runtime role ---


def execute(sql: str, params: list[Any] | None = None) -> None:
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(sql, params)


@pytest.fixture
def recorded(full_capture: IssueWorld) -> Outcome:
    """A recorded bill (5 tablets), one issue linked to it, and a posted entry draft."""
    w = full_capture
    w.receive(w.batch_a, "9")
    w.record(w.bill_entry(number="60", lines=[(w.item, "5")]))
    return w.issue("3", book=BOOK, number="60")


@pytest.mark.parametrize(
    ("table", "statement"),
    [
        ("clinic_issuing_billline", "UPDATE clinic_issuing_billline SET quantity = 99"),
        ("clinic_issuing_billline", "DELETE FROM clinic_issuing_billline"),
        ("clinic_issuing_billline", "TRUNCATE clinic_issuing_billline"),
        ("clinic_issuing_issuebilllink", "UPDATE clinic_issuing_issuebilllink SET quantity = 1"),
        ("clinic_issuing_issuebilllink", "DELETE FROM clinic_issuing_issuebilllink"),
        ("clinic_issuing_issuebilllink", "TRUNCATE clinic_issuing_issuebilllink"),
        ("clinic_issuing_billreference", "DELETE FROM clinic_issuing_billreference"),
        ("clinic_issuing_billreference", "TRUNCATE clinic_issuing_billreference"),
    ],
)
def test_the_runtime_role_cannot_change_or_delete_lines_links_and_bills(
    recorded: Outcome, table: str, statement: str
) -> None:
    with pytest.raises(ProgrammingError, match="permission denied"):
        execute(statement)


def test_a_bill_reference_update_is_refused_by_its_trigger(recorded: Outcome) -> None:
    with pytest.raises(IntegrityError, match="append-only"):
        execute("UPDATE clinic_issuing_billreference SET page = 'x'")
    with pytest.raises(IntegrityError, match="append-only"), transaction.atomic():
        BillReference.objects.update(bill_type="missing_medicine")
    assert BillReference.objects.get().bill_type == "ordinary"


def test_a_posted_issue_draft_never_changes_and_no_draft_is_deleted(
    recorded: Outcome, issue_world: IssueWorld
) -> None:
    w = issue_world
    with pytest.raises(IntegrityError, match="never changes"):
        execute("UPDATE clinic_issuing_issuedraft SET purpose_note = 'x'")
    with pytest.raises(IntegrityError, match="never changes"), transaction.atomic():
        IssueDraft.objects.update(quantity_base=Decimal(1))
    with pytest.raises(IntegrityError, match="never deleted"):
        execute("DELETE FROM clinic_issuing_issuedraft")
    draft = w.draft("1")  # a draft is not deleted either (it is abandoned)
    with pytest.raises(IntegrityError, match="never deleted"), transaction.atomic():
        IssueDraft.objects.filter(pk=draft.pk).delete()
    assert IssueDraft.objects.get(posted_document_id=recorded.document_id).quantity_base == Decimal(
        3
    )


def test_the_lines_of_a_posted_bill_entry_cannot_be_added_changed_or_removed(
    recorded: Outcome, issue_world: IssueWorld
) -> None:
    w = issue_world
    entry = BillEntryDraft.objects.get()
    assert entry.status == "posted"
    with pytest.raises(IntegrityError, match="never change"), transaction.atomic():
        BillEntryDraftLine.objects.create(
            draft=entry, line_no=9, item=w.item, entered_quantity=1, quantity_base=1
        )
    with pytest.raises(IntegrityError, match="never change"):
        execute("UPDATE clinic_issuing_billentrydraftline SET quantity_base = 9")
    with pytest.raises(IntegrityError, match="never change"):
        execute("DELETE FROM clinic_issuing_billentrydraftline")
    with pytest.raises(IntegrityError, match="never changes"), transaction.atomic():
        BillEntryDraft.objects.update(book="SYN-X")
    assert entry.lines.count() == 1


def test_links_beyond_a_line_or_to_another_items_line_are_refused_at_commit(
    full_capture: IssueWorld,
) -> None:
    w = full_capture
    w.receive(w.batch_a, "9")
    other, _ = second_item(w)
    w.record(w.bill_entry(number="61", lines=[(w.item, "3"), (other, "3")]))
    line, other_line = BillLine.objects.order_by("line_no")
    first = w.issue("3", book=BOOK, number="61")
    # A second whole link to the already full line, written past the service.
    again = issue_row(w.issue("1", pending="bill_later"))
    document = PostedDocument.objects.get(pk=first.document_id)
    with transaction.atomic():
        IssueBillLink.objects.create(
            issue=again, bill_line=line, quantity=Decimal(1), document=document
        )
        with pytest.raises(IntegrityError, match="linked beyond its quantity"):
            force_deferred_checks()
        transaction.set_rollback(True)
    with transaction.atomic():
        IssueBillLink.objects.create(
            issue=again, bill_line=other_line, quantity=Decimal(1), document=document
        )
        with pytest.raises(IntegrityError, match="only to a bill line of its own item"):
            force_deferred_checks()
        transaction.set_rollback(True)
    assert IssueBillLink.objects.count() == 1


def test_links_to_a_missing_medicine_line_or_a_non_sale_or_unposted_issue_are_refused(
    full_capture: IssueWorld,
) -> None:
    """Migration 0003 (review round 1, finding 10): written past the services, at commit."""
    w = full_capture
    w.receive(w.batch_a, "9")
    w.record(w.bill_entry(number="62", lines=[(w.item, "5")]))
    w.record(
        w.bill_entry(
            book="SYN-BOOK-M", number="63", bill_type="missing_medicine", lines=[(w.item, "5")]
        )
    )
    ordinary = BillLine.objects.get(bill__number="62")
    missing = BillLine.objects.get(bill__number="63")
    waiting = issue_row(w.issue("1", pending="bill_later"))
    used = issue_row(w.issue("1", purpose="clinic_use", note="SYN dressing", pending="non_sale"))
    unposted = w.draft("1")
    document = waiting.posted_document
    assert document is not None
    for issue, line, message in [
        (waiting, missing, "missing-medicine bill line is never linked"),
        (used, ordinary, "only a posted dispensed issue"),
        (unposted, ordinary, "only a posted dispensed issue"),
    ]:
        with transaction.atomic():
            IssueBillLink.objects.create(
                issue=issue, bill_line=line, quantity=Decimal(1), document=document
            )
            with pytest.raises(IntegrityError, match=message):
                force_deferred_checks()
            transaction.set_rollback(True)
    assert not IssueBillLink.objects.exists()


def test_a_book_or_number_too_long_is_refused_never_cut(full_capture: IssueWorld) -> None:
    """Review round 1, finding 6: a cut number could match another bill."""
    w = full_capture
    w.receive(w.batch_a, "9")
    long_number = "SYN-" + "9" * 29  # 33 characters
    entry = partial(w.bill_entry, lines=[(w.item, "1")])
    assert code_of(lambda: entry(number=long_number)) is ErrorCode.INVALID_VALUE
    assert code_of(lambda: entry(book="SYN-" + "B" * 29)) is ErrorCode.INVALID_VALUE
    before = issue_documents()
    assert code_of(lambda: w.issue("1", book=BOOK, number=long_number)) is ErrorCode.INVALID_VALUE
    assert issue_documents() == before and not BillReference.objects.exists()
    w.issue("1", book=BOOK, number="SYN-" + "9" * 28)  # 32 characters fit
    assert BillReference.objects.get().number == "SYN-" + "9" * 28


def test_a_bill_line_cannot_be_zero_or_negative(recorded: Outcome) -> None:
    bill = BillReference.objects.get()
    line = BillLine.objects.get()
    for bad in (Decimal(0), Decimal(-1)):
        with pytest.raises(IntegrityError), transaction.atomic():
            BillLine.objects.create(
                bill=bill,
                line_no=7,
                item=line.item,
                entered_quantity=bad,
                quantity=bad,
                document=line.document,
            )


# --- nothing is derived ---


def test_a_bill_is_never_derived_from_issues_failures_pending_or_reversals(
    full_capture: IssueWorld,
) -> None:
    w = full_capture
    w.receive(w.batch_a, "6")
    assert BillReference.objects.count() == 0
    pendinged = w.issue("1", pending="unknown")  # pending, no bill
    w.issue("1", purpose="clinic_use", note="SYN clinic", pending="")  # non-sale, no bill
    assert code_of(lambda: w.issue("99")) is ErrorCode.INSUFFICIENT_STOCK  # failed issue
    reversed_issue = w.issue("1", pending="bill_later")
    reverse(w, reversed_issue)
    assert BillReference.objects.count() == 0
    assert BillLine.objects.count() == 0 and IssueBillLink.objects.count() == 0
    # Only an explicit capture or entry adds a bill, one each.
    w.issue("1", book=BOOK, number="70")
    assert BillReference.objects.count() == 1
    w.record(w.bill_entry(number="71", lines=[(w.item, "2")]))
    assert BillReference.objects.count() == 2
    reverse(w, pendinged)
    assert BillReference.objects.count() == 2
    assert ledger.verify_projections() == []


def test_a_period_line_without_a_link_is_listed_for_reconciliation_only(
    issue_world: IssueWorld,
) -> None:
    w = issue_world
    w.receive(w.batch_a, "6")
    w.record(w.bill_entry(number="72", lines=[(w.item, "2")]))
    w.record(w.bill_entry(number="73", bill_type="missing_medicine", lines=[(w.item, "1")]))
    lines = list(references.unlinked_period_lines())
    assert [ln.bill.number for ln in lines] == [
        "72"
    ]  # the missing-medicine bill is not a period line
    day = date(2026, 11, 3)
    assert {b.number for b in references.bills_in(day, day)} == {"72", "73"}
    assert not references.bills_in(date(2026, 11, 4), date(2026, 11, 30)).exists()
