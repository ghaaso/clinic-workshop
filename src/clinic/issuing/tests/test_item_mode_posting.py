"""Issue posting follows the medicine's own bill mode, not only the clinic default (G05-23,
S05 proposal 9; D04-32).

S05's per-item mode (``reconciliation.modes.set_item_mode``) used to decide a period's mode
only; issue posting asked the clinic default. Now step 2 and the post check the reference
against the medicine's mode (its own, else the clinic default), the posted issue records that
mode, and a bill is entered for a pending issue only if that issue was posted in full capture
(its ``posted_mode``), so neither a full-capture medicine in a count-derived clinic nor the
reverse is stranded: S05 releases count-derived issues by their ``posted_mode``. The clinic
default with no setting row is count-derived. Synthetic throughout.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import date

import pytest

from clinic.catalogue import services as catalogue
from clinic.identity.testing import Clock
from clinic.inventory import ledger
from clinic.issuing import issues, pending, references
from clinic.issuing.models import BillReference, IssueBillLink, IssueDraft
from clinic.issuing.testing import IssueWorld, build_issue_world
from clinic.issuing.tests.test_issue_faults import ISSUE_POINTS, _state
from clinic.issuing.tests.test_issue_screens import signed_in
from clinic.operations import faults
from clinic.operations.faults import InjectedFault
from clinic.operations.kernel import Outcome
from clinic.operations.models import PostedDocument
from clinic.operations.testing import random_tag
from clinic.reconciliation import modes
from clinic.shared.errors import ClinicError, ErrorCode


def code_of(call: Callable[[], object]) -> ErrorCode:
    with pytest.raises(ClinicError) as raised:
        call()
    return raised.value.code


def set_item_mode(w: IssueWorld, mode: str) -> None:
    w.item.refresh_from_db()
    modes.set_item_mode(
        w.stock.ctx().authority, w.item.pk, mode=mode, level=None,
        expected_mode=w.item.reconciliation_mode, expected_level=None,
    )  # fmt: skip
    w.item.refresh_from_db()


def issue_row(outcome: Outcome) -> IssueDraft:
    return IssueDraft.objects.get(posted_document_id=outcome.document_id)


def issues_posted() -> int:
    return PostedDocument.objects.filter(doc_type="issue", purpose="post").count()


@pytest.mark.django_db
def test_a_full_capture_medicine_in_a_count_derived_clinic_captures_and_is_billed_later(
    issue_world: IssueWorld, frozen_clock: Clock, password: str
) -> None:
    w = issue_world
    assert issues.current_mode() == "count_derived"
    set_item_mode(w, "full_capture")
    w.receive(w.batch_a, "9")
    captured = w.issue("2", book="SYN-BOOK-A", number="0101")
    assert captured.result["mode"] == "full_capture"
    assert captured.result["reference_state"] == "linked"
    assert issue_row(captured).posted_mode == "full_capture"
    assert BillReference.objects.get(number="0101").captured_at_issue
    # A pending issue of the medicine keeps its way out of the queue: its bill is entered for
    # it, although the clinic default is count-derived (before: refused, stranded for good).
    waiting = issue_row(w.issue("1"))
    assert waiting.posted_mode == "full_capture"
    client = signed_in(w.counter, password, frozen_clock)
    html = client.get("/issue/pending/").content.decode()
    assert f"/bills/new/?for_issue={waiting.pk}" in html
    w.record(w.bill_entry(number="0102", lines=[(w.item, "1")], for_issue=waiting))
    assert references.is_linked(waiting)
    assert BillReference.objects.get(number="0102").mode == "full_capture"
    assert list(pending.pending_issues()) == []
    # Back to the clinic default: a bill at the counter is refused again.
    set_item_mode(w, "")
    before = issues_posted()
    draft = w.draft("1")
    assert code_of(lambda: w.post(draft, book="SYN-BOOK-A", number="0103")) is (
        ErrorCode.INVALID_VALUE
    )
    assert issues_posted() == before
    assert ledger.on_hand(w.batch_a, w.pharmacy) == 6


@pytest.mark.django_db
def test_a_count_derived_medicine_in_a_full_capture_clinic_refuses_a_bill_at_the_counter(
    full_capture: IssueWorld, frozen_clock: Clock, password: str
) -> None:
    w = full_capture
    assert issues.current_mode() == "full_capture"
    set_item_mode(w, "count_derived")
    w.receive(w.batch_a, "9")
    before = issues_posted()
    draft = w.draft("2")
    assert code_of(lambda: w.post(draft, book="SYN-BOOK-A", number="0201")) is (
        ErrorCode.INVALID_VALUE
    )
    draft.refresh_from_db()
    assert (draft.status, issues_posted(), BillReference.objects.count()) == ("draft", before, 0)
    outcome = w.post(draft)
    assert outcome.result["mode"] == "count_derived"
    issued = issue_row(outcome)
    assert issued.posted_mode == "count_derived"
    # Changed expectation (root gate PQ-02, D04-32): this said its bill is a period line and
    # refused an entry for the issue. The medicine has no count, so no S05 period will release
    # the issue; the pending list offers the entry and the bill links it. Inside a period it is
    # still refused (``test_period_mode_posting.py``).
    client = signed_in(w.counter, password, frozen_clock)
    html = client.get("/issue/pending/").content.decode()
    assert f"/bills/new/?for_issue={issued.pk}" in html
    w.record(w.bill_entry(number="0202", lines=[(w.item, "2")], for_issue=issued))
    assert IssueBillLink.objects.count() == 1


@pytest.mark.django_db
def test_step_2_is_checked_against_the_medicines_mode(full_capture: IssueWorld) -> None:
    w = full_capture
    set_item_mode(w, "count_derived")
    w.receive(w.batch_a, "9")
    draft = w.draft("1")

    def save() -> IssueDraft:
        return issues.save_reference(
            w.ctx().authority, draft.pk, draft.version, purpose="dispense",
            bill_book="SYN-BOOK-A", bill_number="0301", occurred_at=w.ctx().at,
        )  # fmt: skip

    assert code_of(save) is ErrorCode.INVALID_VALUE
    set_item_mode(w, "full_capture")
    save()
    draft.refresh_from_db()
    assert draft.bill_number == "0301"


@pytest.mark.django_db
def test_a_mode_switch_between_draft_and_post_is_decided_at_the_post(
    full_capture: IssueWorld,
) -> None:
    """Full capture when step 2 was saved with a bill, count-derived at the post: the bill is
    refused and nothing is posted; posted pending, the issue takes the mode in force then. The
    other way, a pending draft saved in count-derived mode posts as full capture after the
    switch."""
    w = full_capture
    w.receive(w.batch_a, "9")
    draft = w.draft("1")
    issues.save_reference(
        w.ctx().authority, draft.pk, draft.version, purpose="dispense", bill_book="SYN-BOOK-A",
        bill_number="0401", occurred_at=w.ctx().at,
    )  # fmt: skip
    draft.refresh_from_db()
    set_item_mode(w, "count_derived")
    before = issues_posted()
    assert code_of(lambda: w.post(draft, book="SYN-BOOK-A", number="0401")) is (
        ErrorCode.INVALID_VALUE
    )
    draft.refresh_from_db()
    assert (draft.status, draft.posted_mode, issues_posted()) == ("draft", "", before)
    assert issue_row(w.post(draft)).posted_mode == "count_derived"

    other = w.draft("1")
    issues.save_reference(
        w.ctx().authority, other.pk, other.version, purpose="dispense",
        pending_reason="bill_later", occurred_at=w.ctx().at,
    )  # fmt: skip
    other.refresh_from_db()
    set_item_mode(w, "full_capture")
    assert issue_row(w.post(other)).posted_mode == "full_capture"


@pytest.mark.django_db
def test_step_2_and_the_issue_page_name_the_medicines_own_mode(
    issue_world: IssueWorld, frozen_clock: Clock, password: str
) -> None:
    w = issue_world
    set_item_mode(w, "full_capture")
    w.receive(w.batch_a, "9")
    draft = w.draft("1")
    client = signed_in(w.counter, password, frozen_clock)
    html = client.get(f"/issue/{draft.pk}/reference/").content.decode()
    assert "Bill mode (this medicine)" in html
    assert 'name="bill_reference"' in html  # the full-capture field is offered


# --- fault injection with real commits, and a replay ------------------------------------------


@pytest.fixture
def committed_world(committed_db: None, frozen_clock: Clock) -> IssueWorld:
    """A count-derived clinic (no setting row) with one full-capture medicine."""
    w = build_issue_world(frozen_clock.now())
    set_item_mode(w, "full_capture")
    w.receive(w.batch_a, "5")
    return w


@pytest.mark.parametrize("point", ISSUE_POINTS)
def test_a_fault_while_posting_under_the_medicines_mode_rolls_back_and_the_key_posts_once(
    committed_world: IssueWorld, point: str
) -> None:
    w = committed_world
    draft = w.draft("3")
    before = _state()
    with faults.inject(faults.fail_at(point)), pytest.raises(InjectedFault):
        w.post(draft, book="SYN-BOOK-A", number="0501")
    assert _state() == before, point
    draft.refresh_from_db()
    assert (draft.status, draft.version, draft.posted_mode) == ("draft", 1, ""), point
    key = draft.post_key
    outcome = w.post(draft, key=key, book="SYN-BOOK-A", number="0501")
    assert not outcome.replayed and outcome.result["mode"] == "full_capture"
    again = w.post(draft, key=key, book="SYN-BOOK-A", number="0501")
    assert again.replayed and again.document_id == outcome.document_id
    assert issue_row(outcome).posted_mode == "full_capture"
    assert ledger.on_hand(w.batch_a, w.pharmacy) == 2
    assert IssueBillLink.objects.count() == 1
    assert ledger.verify_projections() == []


def test_a_replay_after_the_mode_switch_returns_the_first_result(
    committed_world: IssueWorld,
) -> None:
    """The key's first outcome stands: resent after a switch to count-derived, the post replays
    the full-capture result instead of refusing the bill it carries."""
    w = committed_world
    draft = w.draft("1")
    key = uuid.uuid4()
    first = w.post(draft, key=key, book="SYN-BOOK-A", number="0601")
    set_item_mode(w, "count_derived")
    again = w.post(draft, key=key, book="SYN-BOOK-A", number="0601", version=1)
    assert again.replayed and again.document_id == first.document_id
    assert again.result["mode"] == "full_capture"


def _other_item(w: IssueWorld) -> object:
    return catalogue.create_item(
        w.stock.ctx().authority, sku=f"SYN-{random_tag(8)}",
        display_name=f"SYN Ibuprofen {random_tag(6)}", strength_text="200 mg",
        dosage_form="tablet", base_unit="tablet", quantum="1", pack_label="strip",
        units_per_pack="10", effective_from=date(2026, 1, 1),
    )  # fmt: skip


@pytest.mark.django_db
def test_a_bill_entered_first_from_the_bill_book_is_cited_by_a_full_capture_issue(
    issue_world: IssueWorld,
) -> None:
    """Review P2-1: in a count-derived clinic, a bill-book entry whose medicines are all in full
    capture is a full-capture bill, so the medicine's issue can cite it at the counter. Before,
    it took the clinic default (count-derived): the capture was refused, a pending issue could
    not get the bill (already recorded) and S05 never releases a full-capture issue."""
    w = issue_world
    set_item_mode(w, "full_capture")
    w.receive(w.batch_a, "9")
    w.record(w.bill_entry(number="0801", lines=[(w.item, "2")]))
    assert BillReference.objects.get(number="0801").mode == "full_capture"
    issued = issue_row(w.issue("2", book="SYN-BOOK-A", number="0801"))
    assert issued.posted_mode == "full_capture" and references.is_linked(issued)
    assert list(pending.pending_issues()) == []


@pytest.mark.django_db
def test_a_bill_with_a_count_derived_medicine_keeps_the_clinic_default(
    issue_world: IssueWorld,
) -> None:
    """One line of a medicine without a mode of its own (count-derived by the clinic default)
    leaves the bill count-derived; recorded, not solved: such a mixed bill is not linked to the
    full-capture medicine's issue (D04-32)."""
    w = issue_world
    set_item_mode(w, "full_capture")
    other = _other_item(w)
    w.record(w.bill_entry(number="0802", lines=[(w.item, "1"), (other, "1")]))
    assert BillReference.objects.get(number="0802").mode == "count_derived"
