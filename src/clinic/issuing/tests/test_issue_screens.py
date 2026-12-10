"""The S04 screens: every route refuses anonymous and unauthorized callers, every page stays in
its registered regions (the S01 structural audit), and the flows work through the screens:
issue in two steps, post once, see the result after a lost response, print the acknowledgment
(a print failure changes nothing), pending references with an owner, and bill-book entries in
both modes. Server-rendered HTML only; this is not a usability test.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from django.test import Client
from django.utils import timezone

from clinic.identity.models import Delegation, IdentityEvent, User
from clinic.identity.testing import Clock, enrol, sign_in_client
from clinic.inventory.models import StockMovement
from clinic.issuing import views
from clinic.issuing.models import BillEntryDraft, BillReference, IssueDraft, PendingOwner
from clinic.issuing.testing import IssueWorld, make_counter
from clinic.operations import faults
from clinic.operations.faults import InjectedFault
from clinic.operations.models import AuditEvent, OperationRecord, PostedDocument
from clinic.ui.screens import BY_KEY
from clinic.ui.tests.test_screens import check_page

pytestmark = pytest.mark.django_db

ANY = uuid.UUID(int=1)
ROUTES = [
    "/issue/",
    "/issue/history/",
    "/issue/pending/",
    f"/issue/{ANY}/",
    f"/issue/{ANY}/reference/",
    f"/issue/{ANY}/abandon/",
    f"/issue/{ANY}/posted/",
    f"/issue/{ANY}/acknowledgment/",
    "/bills/",
    "/bills/new/",
    f"/bills/{ANY}/1/",
    f"/bills/{ANY}/2/",
    f"/bills/{ANY}/3/",
    f"/bills/{ANY}/abandon/",
]


def signed_in(user: User, password: str, clock: Clock) -> Client:
    user.set_password(password)
    user.must_change_password = False
    user.save()
    enrol(user, clock.now())
    return sign_in_client(user, password, clock)


def page(client: Client, url: str, screen: str) -> str:
    response = client.get(url)
    assert response.status_code == 200, (url, response.status_code)
    html = response.content.decode()
    check_page(html, BY_KEY[screen].regions)
    return html


def now_text(clock: Clock) -> str:
    return f"{timezone.localtime(clock.now()):%Y-%m-%d %H:%M}"


def documents(doc_type: str = "issue") -> int:
    return PostedDocument.objects.filter(doc_type=doc_type, purpose="post").count()


def step1(client: Client, w: IssueWorld, quantity: str = "3", **extra: str) -> IssueDraft:
    response = client.post(
        "/issue/", {"item_pack": f"{w.item.pk}:", "quantity": quantity, "batch": "",
                    "override_reason": "", **extra},
    )  # fmt: skip
    assert response.status_code == 302, response.content.decode()[:2000]
    location = response["Location"]
    assert location.startswith("/issue/") and location.endswith("/reference/"), location
    return IssueDraft.objects.get(pk=location.split("/")[2])


def step2(
    client: Client, draft: IssueDraft, clock: Clock, *, kind: str = "bill_later",
    action: str = "post", **extra: str,
) -> Any:  # fmt: skip
    draft.refresh_from_db()
    data = {"version": str(draft.version), "kind": kind, "use_note": "",
            "occurred_at": now_text(clock), "action": action, **extra}  # fmt: skip
    return client.post(f"/issue/{draft.pk}/reference/", data)


@pytest.fixture
def counter(issue_world: IssueWorld, password: str, frozen_clock: Clock) -> Client:
    return signed_in(issue_world.counter, password, frozen_clock)


@pytest.fixture
def stocked(issue_world: IssueWorld) -> IssueWorld:
    issue_world.receive(issue_world.batch_a, "5")
    issue_world.receive(issue_world.batch_b, "10")
    return issue_world


# --- authorization --------------------------------------------------------------------------


def test_every_route_refuses_anonymous_and_unauthorized_callers(
    issue_world: IssueWorld, password: str, frozen_clock: Clock
) -> None:
    anonymous = Client()
    outsider = signed_in(make_counter("syn-outsider", frozen_clock.now()), password, frozen_clock)
    # The outsider holds only catalogue.read: take the counter grants away by a fresh person.
    plain = User.objects.create_user("syn-plain", "SYN Plain", password)
    plain_client = sign_in_client(plain, password, frozen_clock)
    for url in ROUTES:
        for method in (anonymous.get, anonymous.post):
            response = method(url)
            assert response.status_code == 302 and "/login/" in response["Location"], url
        assert plain_client.get(url).status_code == 403, url
        assert plain_client.post(url, {"version": "1"}).status_code == 403, url
    # A counter person never opens another person's drafts.
    assert outsider.get("/issue/").status_code == 200
    assert not StockMovement.objects.filter(kind="issue").exists()


def test_a_draft_or_bill_entry_of_someone_else_answers_like_a_missing_one(
    stocked: IssueWorld, counter: Client, password: str, frozen_clock: Clock
) -> None:
    draft = step1(counter, stocked)
    entry = stocked.bill_entry()
    other = signed_in(make_counter("syn-other", frozen_clock.now()), password, frozen_clock)
    for url in (f"/issue/{draft.pk}/", f"/issue/{draft.pk}/reference/",
                f"/issue/{draft.pk}/abandon/", f"/bills/{entry.pk}/1/", f"/bills/{entry.pk}/2/",
                f"/bills/{entry.pk}/3/", f"/bills/{entry.pk}/abandon/"):  # fmt: skip
        assert other.get(url).status_code == 403, url
    assert step2(other, draft, frozen_clock).status_code == 403
    assert documents() == 0


def test_post_is_unavailable_without_issue_post(
    stocked: IssueWorld, password: str, frozen_clock: Clock
) -> None:
    """Gate finding U3 on the built UI-15: the screen opens with issue.create; posting needs
    issue.post, shown unavailable with the reason, and refused if sent anyway."""
    from clinic.identity import services as identity

    preparer, _ = identity.console_bootstrap(
        "syn-prep", "SYN Prep", ["catalogue.read", "stock.read", "issue.create"],
        reason="synthetic S04 test", at=frozen_clock.now(),
    )  # fmt: skip
    client = signed_in(preparer, password, frozen_clock)
    draft = step1(client, stocked)
    html = page(client, f"/issue/{draft.pk}/reference/", "issue_reference")
    # G-UI-09: an unavailable action is a disabled button described by its visible reason.
    expected = 'type="button" class="secondary" disabled aria-describedby="why-button-1"'
    assert expected + ">Post issue</button>" in html
    # P-02: the reason is the plain refusal with the capability as a trailing reference.
    assert "Your access does not include posting issues (issue.post)" in html
    # G-UI-09: with Post unavailable, Save draft is the one filled button on the step.
    assert '<button type="submit" name="action" value="save">Save draft</button>' in html
    assert step2(client, draft, frozen_clock).status_code == 403
    assert step2(client, draft, frozen_clock, action="save").status_code == 302
    assert documents() == 0


# --- the issue flow -------------------------------------------------------------------------


def test_issue_in_two_steps_posts_once_and_shows_the_result(
    stocked: IssueWorld, counter: Client, frozen_clock: Clock
) -> None:
    html = page(counter, "/issue/", "issue")
    assert "Bill mode" in html and "Count-derived" in html
    html = page(counter, f"/issue/?item={stocked.item.pk}", "issue")
    # G-UI-09: facts are a definition list in R1 now (was "label: <strong>value</strong>").
    assert "<dt>Available to issue</dt><dd>15 tablet</dd>" in html
    assert "<dt>Suggested batch (FEFO)</dt><dd>SYN-A</dd>" in html
    draft = step1(counter, stocked, "7")
    html = page(counter, f"/issue/{draft.pk}/reference/", "issue_reference")
    assert f"/operations/{draft.post_key}/" in html
    # G-UI-09: Post is the filled button, Save draft the outlined one.
    assert 'value="post">Post issue</button>' in html
    assert 'value="save" class="secondary">Save draft</button>' in html
    assert "Bill book and number" not in html, "count-derived mode asks for no bill"
    response = step2(counter, draft, frozen_clock)
    assert response.status_code == 302 and response["Location"] == f"/issue/{draft.pk}/posted/"
    draft.refresh_from_db()
    assert draft.status == "posted" and draft.pending_reason == "bill_later"
    number = draft.posted_document.number  # type: ignore[union-attr]
    html = page(counter, f"/issue/{draft.pk}/posted/", "issue_result")
    assert number in html and "None (stock only)" in html
    # FEFO: 5 from batch A (first expiry), 2 from batch B.
    html = page(counter, f"/issue/{draft.pk}/acknowledgment/", "issue_acknowledgment")
    assert html.count("SYN-") >= 2 and "An issue has no patient field" in html
    moved = StockMovement.objects.filter(document=draft.posted_document).order_by("line_no")
    assert [(m.batch.lot, -m.delta) for m in moved] == [
        ("SYN-A", Decimal(5)),
        ("SYN-B", Decimal(2)),
    ]
    html = page(counter, "/issue/history/", "issue_history")
    assert number in html and "Pending: Bill to be written later" in html
    html = page(counter, "/issue/pending/", "pending_references")
    assert number in html and "Bill to be written later" in html
    # Changed expectation (root gate PQ-02, D04-32): this count-derived issue comes before any
    # count of the medicine, so no S05 period will release it; it takes its bill like a
    # full-capture issue, and the list offers the entry (it said "Bill entered from the bill
    # book later" before).
    assert f"Enter the bill for {number}" in html


def test_an_override_needs_a_reason_and_an_unusable_batch_is_refused_on_the_form(
    stocked: IssueWorld, counter: Client
) -> None:
    data = {"item_pack": f"{stocked.item.pk}:", "quantity": "2",
            "batch": str(stocked.batch_b.pk), "override_reason": ""}  # fmt: skip
    response = counter.post("/issue/", data)
    assert response.status_code == 200
    html = response.content.decode()
    check_page(html, BY_KEY["issue"].regions)
    assert "Required when the batch is changed." in html and 'role="alert"' in html
    data["override_reason"] = "SYN shelf front"
    assert counter.post("/issue/", data).status_code == 302
    draft = IssueDraft.objects.latest("created_at")
    assert draft.batch_id == stocked.batch_b.pk and draft.override_reason == "SYN shelf front"


def test_a_resubmission_after_the_commit_never_issues_twice(
    stocked: IssueWorld, counter: Client, frozen_clock: Clock
) -> None:
    """The response to Post was lost: pressing Post again, from the same form, replays the
    first outcome and lands on the posted issue."""
    draft = step1(counter, stocked)
    draft.refresh_from_db()
    version = str(draft.version)
    assert step2(counter, draft, frozen_clock).status_code == 302
    again = step2(counter, draft, frozen_clock, version=version)
    assert again.status_code == 302 and again["Location"] == f"/issue/{draft.pk}/posted/"
    assert documents() == 1
    assert OperationRecord.objects.filter(pk=draft.post_key).count() == 1


def test_a_timeout_before_the_commit_leaves_nothing_and_the_same_key_then_posts_once(
    stocked: IssueWorld, counter: Client, frozen_clock: Clock
) -> None:
    draft = step1(counter, stocked)
    for point in ("after_document", "after_movements", "after_references", "after_audit",
                  "after_operation_record", "before_commit"):  # fmt: skip
        with faults.inject(faults.fail_at(point)), pytest.raises(InjectedFault):
            step2(counter, draft, frozen_clock)
        draft.refresh_from_db()
        assert draft.status == "draft", point
        assert documents() == 0 and not StockMovement.objects.filter(kind="issue").exists()
        assert not OperationRecord.objects.filter(pk=draft.post_key).exists(), point
        status = counter.get(f"/operations/{draft.post_key}/", HTTP_ACCEPT="application/json")
        assert status.json()["state"] == "not_found", point
    assert step2(counter, draft, frozen_clock).status_code == 302
    draft.refresh_from_db()
    assert draft.status == "posted" and documents() == 1
    record = OperationRecord.objects.get(pk=draft.post_key)
    assert record.document_id == draft.posted_document_id


def test_after_a_lost_response_operation_status_tells_the_clerk_the_result(
    stocked: IssueWorld, counter: Client, frozen_clock: Clock
) -> None:
    """The commit happened but the page never arrived: Operation status for the draft's key
    says posted with the document number (the counter bundle has no audit.read, so it is the
    durable receipt rather than History), and step 2 now opens the posted issue."""
    draft = step1(counter, stocked)
    assert step2(counter, draft, frozen_clock).status_code == 302
    draft.refresh_from_db()
    number = draft.posted_document.number  # type: ignore[union-attr]
    status = counter.get(f"/operations/{draft.post_key}/", HTTP_ACCEPT="application/json")
    assert status.json()["state"] == "posted" and status.json()["document_number"] == number
    html = counter.get(f"/operations/{draft.post_key}/").content.decode()
    assert number in html
    response = counter.get(f"/issue/{draft.pk}/reference/")
    assert response.status_code == 302 and response["Location"] == f"/issue/{draft.pk}/posted/"


def test_a_printer_failure_after_the_commit_changes_nothing(
    stocked: IssueWorld, counter: Client, frozen_clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    draft = step1(counter, stocked)
    assert step2(counter, draft, frozen_clock).status_code == 302

    def counts() -> tuple[int, ...]:
        return (
            PostedDocument.objects.count(),
            StockMovement.objects.count(),
            OperationRecord.objects.count(),
            AuditEvent.objects.count(),
            IssueDraft.objects.filter(status="posted").count(),
        )

    before = counts()

    def broken(*args: object, **kwargs: object) -> object:
        raise OSError("SYN printer offline")

    with monkeypatch.context() as patched:  # not monkeypatch.undo(): that unfreezes the clock
        patched.setattr(views, "_movement_table", broken)
        counter.raise_request_exception = False
        assert counter.get(f"/issue/{draft.pk}/acknowledgment/").status_code == 500
        counter.raise_request_exception = True
    assert counts() == before
    for _ in range(2):  # printing again is a read too
        page(counter, f"/issue/{draft.pk}/acknowledgment/", "issue_acknowledgment")
    page(counter, f"/issue/{draft.pk}/posted/", "issue_result")
    assert counts() == before


def test_the_expiring_cover_for_issuing_is_shown_on_the_issue_steps(
    stocked: IssueWorld, password: str, frozen_clock: Clock
) -> None:
    """The glossary's expiring-cover state, last shown by the UI-14 prototype."""
    from clinic.identity import services as identity

    borrower, _ = identity.console_bootstrap(
        "syn-borrower", "SYN Borrower", ["catalogue.read", "stock.read", "issue.create"],
        reason="synthetic S04 test", at=frozen_clock.now(),
    )  # fmt: skip
    now = frozen_clock.now()
    Delegation.objects.create(
        delegator=stocked.counter, delegate=borrower, capability_id="issue.post",
        starts_at=now - timedelta(hours=1), ends_at=now + timedelta(days=1),
        created_by=stocked.counter, reason="synthetic cover",
    )  # fmt: skip
    client = signed_in(borrower, password, frozen_clock)
    html = page(client, "/issue/", "issue")
    # P-02: the meaning first, the capability in brackets.
    assert "Your cover for posting issues (issue.post) from SYN Counter ends" in html
    draft = step1(client, stocked)
    html = page(client, f"/issue/{draft.pk}/reference/", "issue_reference")
    assert "Your cover for posting issues (issue.post) from SYN Counter ends" in html
    # P-02 changed the refusal text, so this asserts what it meant: the cover enables Post.
    assert "Your access does not include posting issues" not in html, "the cover lends Post"
    assert 'value="post">Post issue</button>' in html


def test_save_draft_then_change_step_one_then_abandon(
    stocked: IssueWorld, counter: Client, frozen_clock: Clock
) -> None:
    draft = step1(counter, stocked)
    note = {"use_note": "SYN wound dressing"}
    saved = step2(counter, draft, frozen_clock, kind="clinic_use", action="save", **note)
    assert saved.status_code == 302
    draft.refresh_from_db()
    assert (draft.purpose, draft.pending_reason) == ("clinic_use", "non_sale")
    html = page(counter, f"/issue/{draft.pk}/", "issue_edit")
    assert 'value="3"' in html
    response = counter.post(f"/issue/{draft.pk}/", {
        "version": str(draft.version), "item_pack": f"{stocked.item.pk}:", "quantity": "4",
        "batch": "", "override_reason": ""})  # fmt: skip
    assert response.status_code == 302
    draft.refresh_from_db()
    assert draft.quantity_base == 4
    page(counter, f"/issue/{draft.pk}/abandon/", "issue_abandon")
    response = counter.post(
        f"/issue/{draft.pk}/abandon/",
        {"version": str(draft.version), "reason": "SYN entered twice"},
    )
    assert response.status_code == 302
    draft.refresh_from_db()
    assert draft.status == "abandoned"
    assert counter.get(f"/issue/{draft.pk}/reference/").status_code == 403
    assert documents() == 0


def test_a_stale_version_on_step_two_is_a_conflict_on_the_form(
    stocked: IssueWorld, counter: Client, frozen_clock: Clock
) -> None:
    draft = step1(counter, stocked)
    stale = str(draft.version)
    assert step2(counter, draft, frozen_clock, action="save").status_code == 302
    response = counter.post(f"/issue/{draft.pk}/reference/", {
        "version": stale, "kind": "unknown", "use_note": "", "occurred_at": now_text(frozen_clock),
        "action": "post"})  # fmt: skip
    assert response.status_code == 200 and documents() == 0
    assert "changed" in response.content.decode().lower()


# --- full capture and bills ------------------------------------------------------------------


def test_full_capture_takes_the_bill_at_the_issue_and_lists_it(
    full_capture: IssueWorld, frozen_clock: Clock, password: str
) -> None:
    full_capture.receive(full_capture.batch_a, "5")
    client = signed_in(full_capture.counter, password, frozen_clock)
    draft = step1(client, full_capture, "2")
    html = page(client, f"/issue/{draft.pk}/reference/", "issue_reference")
    assert "Dispensed: bill written now" in html and "Bill book and number" in html
    bad = step2(client, draft, frozen_clock, kind="bill", bill_reference="SYN-BOOK-A 0007")
    assert bad.status_code == 200 and "a slash" in bad.content.decode()
    response = step2(client, draft, frozen_clock, kind="bill", bill_reference="SYN-BOOK-A / 0007")
    assert response.status_code == 302
    bill = BillReference.objects.get()
    assert (bill.book, bill.number, bill.captured_at_issue) == ("SYN-BOOK-A", "0007", True)
    html = page(client, "/bills/", "bills")
    assert "SYN-BOOK-A" in html and "At the issue" in html
    html = page(client, f"/issue/{draft.pk}/posted/", "issue_result")
    assert "Linked to bill SYN-BOOK-A 0007" in html


def test_a_bill_entry_for_a_pending_issue_takes_it_off_the_list(
    full_capture: IssueWorld, frozen_clock: Clock, password: str
) -> None:
    full_capture.receive(full_capture.batch_a, "5")
    client = signed_in(full_capture.counter, password, frozen_clock)
    draft = step1(client, full_capture, "2")
    assert step2(client, draft, frozen_clock, kind="other_writer").status_code == 302
    html = page(client, "/issue/pending/", "pending_references")
    link = f"/bills/new/?for_issue={draft.pk}"
    assert link in html and "Bill written by another person" in html
    page(client, link, "bill_source")
    response = client.post(link, {"source_type": "bill_book", "book": "SYN-BOOK-B",
                                  "page": "4", "number": "0042"})  # fmt: skip
    assert response.status_code == 302
    entry = BillEntryDraft.objects.get()
    assert entry.for_issue_id == draft.pk
    html = page(client, f"/bills/{entry.pk}/2/", "bill_details")
    assert "Missing-medicine" not in html.split('data-region="R2"')[1].split("</section>")[0]
    response = client.post(f"/bills/{entry.pk}/2/", {
        "version": str(entry.version), "bill_date": frozen_clock.now().date().isoformat(),
        "bill_type": "ordinary"})  # fmt: skip
    assert response.status_code == 302 and response["Location"] == f"/bills/{entry.pk}/3/"
    entry.refresh_from_db()
    response = client.post(f"/bills/{entry.pk}/3/", {
        "version": str(entry.version), "item_pack": f"{full_capture.item.pk}:", "quantity": "2",
        "action": "add"})  # fmt: skip
    assert response.status_code == 302
    entry.refresh_from_db()
    html = page(client, f"/bills/{entry.pk}/3/", "bill_lines")
    assert "Record bill entry" in html
    # The step has one filled button: Record bill entry (the form's own button is outlined).
    assert 'value="record">Record bill entry</button>' in html
    assert 'value="add" class="secondary">Add line</button>' in html
    response = client.post(f"/bills/{entry.pk}/3/",
                           {"version": str(entry.version), "action": "record"})  # fmt: skip
    assert response.status_code == 302 and response["Location"] == f"/operations/{entry.post_key}/"
    draft.refresh_from_db()
    html = page(client, "/issue/pending/", "pending_references")
    assert draft.posted_document.number not in html  # type: ignore[union-attr]
    assert "No issue is pending a reference." in html
    # Recording again after the commit (a lost response) shows the entry's operation status
    # and records nothing twice (review round 1, finding 4); so does any step of the entry.
    again = client.post(f"/bills/{entry.pk}/3/",
                        {"version": str(entry.version), "action": "record"})  # fmt: skip
    assert again.status_code == 302 and again["Location"] == f"/operations/{entry.post_key}/"
    for step in ("1/", "2/", "abandon/"):
        response = client.get(f"/bills/{entry.pk}/{step}")
        assert response["Location"] == f"/operations/{entry.post_key}/", step
    assert documents("bill_entry") == 1


def test_a_count_derived_bill_entry_with_lines_added_and_removed(
    stocked: IssueWorld, counter: Client, frozen_clock: Clock
) -> None:
    page(counter, "/bills/new/", "bill_source")
    response = counter.post("/bills/new/", {"source_type": "bill_book", "book": "SYN-BOOK-A",
                                            "page": "", "number": "0101"})  # fmt: skip
    entry = BillEntryDraft.objects.get()
    assert response["Location"] == f"/bills/{entry.pk}/2/"
    assert counter.get(f"/bills/{entry.pk}/3/")["Location"] == f"/bills/{entry.pk}/2/"
    counter.post(
        f"/bills/{entry.pk}/2/",
        {
            "version": str(entry.version),
            "bill_date": frozen_clock.now().date().isoformat(),
            "bill_type": "ordinary",
        },
    )
    entry.refresh_from_db()
    for quantity in ("3", "4"):
        entry.refresh_from_db()
        counter.post(f"/bills/{entry.pk}/3/", {"version": str(entry.version), "action": "add",
                     "item_pack": f"{stocked.item.pk}:", "quantity": quantity})  # fmt: skip
    entry.refresh_from_db()
    html = page(counter, f"/bills/{entry.pk}/3/", "bill_lines")
    assert "one line per item" in html.lower() or entry.lines.count() == 1
    line = entry.lines.get()
    for bad in ({"version": "x"}, {"version": str(entry.version), "line": "x"}):
        response = counter.post(f"/bills/{entry.pk}/3/", {"action": "remove", **bad})
        assert response.status_code == 403, bad  # not a server error (finding 8)
    response = counter.post(f"/bills/{entry.pk}/3/", {"version": str(entry.version),
                            "action": "remove", "line": str(line.pk)})  # fmt: skip
    assert response.status_code == 302 and not entry.lines.exists()
    entry.refresh_from_db()
    html = page(counter, f"/bills/{entry.pk}/3/", "bill_lines")
    assert "Record bill entry" not in html, "an entry with no lines cannot be recorded"
    counter.post(f"/bills/{entry.pk}/3/", {"version": str(entry.version), "action": "add",
                 "item_pack": f"{stocked.item.pk}:", "quantity": "3"})  # fmt: skip
    entry.refresh_from_db()
    response = counter.post(f"/bills/{entry.pk}/3/",
                            {"version": str(entry.version), "action": "record"})  # fmt: skip
    assert response.status_code == 302
    bill = BillReference.objects.get()
    assert (bill.mode, bill.captured_at_issue) == ("count_derived", False)
    assert bill.lines.get().quantity == Decimal(3)
    html = page(counter, "/bills/", "bills")
    assert "0101" in html and "From the bill book" in html
    assert "1 ordinary bill line is not fully linked to issues" in html


def test_a_bill_entry_can_be_abandoned(stocked: IssueWorld, counter: Client) -> None:
    counter.post("/bills/new/", {"source_type": "external", "book": "SYN-PAD",
                                 "page": "", "number": "9"})  # fmt: skip
    entry = BillEntryDraft.objects.get()
    page(counter, f"/bills/{entry.pk}/abandon/", "bill_abandon")
    response = counter.post(f"/bills/{entry.pk}/abandon/",
                            {"version": str(entry.version), "reason": "SYN wrong pad"})  # fmt: skip
    assert response.status_code == 302
    entry.refresh_from_db()
    assert entry.status == "abandoned"
    assert counter.get(f"/bills/{entry.pk}/1/").status_code == 403


def test_the_pending_list_takes_an_owner(
    stocked: IssueWorld, counter: Client, frozen_clock: Clock
) -> None:
    draft = step1(counter, stocked)
    assert step2(counter, draft, frozen_clock, kind="unknown").status_code == 302
    html = page(counter, "/issue/pending/", "pending_references")
    assert "No one has taken this list" in html and "Unknown" in html
    response = counter.post("/issue/pending/", {"version": "0", "owner": str(stocked.counter.pk)})
    assert response.status_code == 302
    owner = PendingOwner.objects.get()
    assert owner.owner_id == stocked.counter.pk
    html = page(counter, "/issue/pending/", "pending_references")
    assert "<dt>Owner</dt><dd>SYN Counter</dd>" in html  # G-UI-09: dl.facts, not a bullet
    stale = counter.post("/issue/pending/", {"version": "0", "owner": str(stocked.counter.pk)})
    assert stale.status_code == 200 and PendingOwner.objects.get().version == 1
    assert IdentityEvent.objects.filter(action="issuing.pending.owner").count() == 1


def test_no_screen_asks_for_patient_details(stocked: IssueWorld, counter: Client) -> None:
    """The issue and bill forms carry item, quantity, batch, reference and time only."""
    from clinic.issuing import forms

    names: set[str] = set()
    for form in (forms.IssueItemForm, forms.BillSourceForm, forms.BillDetailsForm,
                 forms.BillLineForm, forms.OwnerForm, forms.AbandonForm):  # fmt: skip
        names |= set(form.base_fields)
    names |= set(forms.IssueReferenceForm.base_fields)
    for word in ("patient", "name", "phone", "mobile", "address", "diagnosis", "cnic"):
        assert not any(word in name for name in names), word
