"""The S05 screens: every route refuses anonymous and unauthorized callers, each route needs the
capability the forest names for it, every page stays in its registered regions (the S01
structural audit), and the flows work through the screens: a count from start to applied
differences (SYN-01), a period with a boundary line acknowledged and its bill then unreversible
at the document page, a case followed from notification to closure, an expiry adjustment by a
maker and a second person, and the item mode.
"""

from __future__ import annotations

import re
import uuid
from decimal import Decimal

import pytest
from django.test import Client

from clinic.identity.models import User
from clinic.identity.testing import Clock, sign_in_client
from clinic.inventory import ledger
from clinic.issuing.tests.test_issue_screens import signed_in
from clinic.operations.models import PostedDocument
from clinic.reconciliation import periods
from clinic.reconciliation.models import (
    AdjustmentDraft,
    BoundaryAssignment,
    CaseEvent,
    Count,
    DiscrepancyCase,
)
from clinic.reconciliation.testing import CountWorld, day, local, make_person
from clinic.shared.errors import ClinicError, ErrorCode
from clinic.ui.screens import BY_KEY
from clinic.ui.tests.test_screens import check_page

pytestmark = pytest.mark.django_db

D = Decimal
ANY = uuid.UUID(int=1)
ROUTES = [
    "/stock/adjust/",
    f"/stock/adjust/{ANY}/",
    "/counts/",
    "/counts/new/",
    f"/counts/{ANY}/",
    f"/counts/{ANY}/cancel/",
    f"/counts/{ANY}/review/",
    f"/counts/{ANY}/set-aside/",
    f"/counts/periods/{ANY}/",
    f"/counts/periods/{ANY}/boundary/",
    f"/counts/periods/{ANY}/post/",
    "/cases/",
    f"/cases/{ANY}/",
    f"/cases/{ANY}/notify/",
    f"/cases/{ANY}/link/",
    f"/cases/{ANY}/cause/",
    f"/cases/{ANY}/close/",
    "/settings/item-mode/",
]


def page(client: Client, url: str, screen: str) -> str:
    response = client.get(url)
    assert response.status_code == 200, (url, response.status_code)
    html = response.content.decode()
    check_page(html, BY_KEY[screen].regions)
    return html


def posted(client: Client, url: str, data: dict[str, str]) -> str:
    """POST that must redirect; returns the redirect target."""
    response = client.post(url, data)
    assert response.status_code == 302, (url, response.content.decode()[:3000])
    return str(response["Location"])


def start(client: Client, w: CountWorld) -> Count:
    location = posted(client, "/counts/new/", {"key": str(uuid.uuid4()), "item": str(w.item.pk)})
    return Count.objects.get(pk=location.split("/")[2])


def observe(client: Client, count: Count, w: CountWorld, quantity: str) -> None:
    count.refresh_from_db()
    posted(client, f"/counts/{count.pk}/", {
        "version": str(count.version), "line": f"{w.batch_a.pk}:{w.pharmacy.pk}",
        "observed": quantity, "method": "counted_by", "observer_name": "SYN Person A",
    })  # fmt: skip


def save(client: Client, count: Count) -> str:
    count.refresh_from_db()
    return posted(client, f"/counts/{count.pk}/", {"action": "save", "version": str(count.version)})


# --- authorization --------------------------------------------------------------------------


def test_every_route_refuses_anonymous_and_unauthorized_callers(
    count_world: CountWorld, password: str, frozen_clock: Clock
) -> None:
    anonymous = Client()
    plain = User.objects.create_user("syn-plain", "SYN Plain", password)
    plain_client = sign_in_client(plain, password, frozen_clock)
    for url in ROUTES:
        for method in (anonymous.get, anonymous.post):
            response = method(url)
            assert response.status_code == 302 and "/login/" in response["Location"], url
        assert plain_client.get(url).status_code == 403, url
        assert plain_client.post(url, {"version": "1"}).status_code == 403, url
    assert not Count.objects.exists()


def test_each_route_needs_the_capability_the_forest_names(
    count_world: CountWorld, password: str, frozen_clock: Clock
) -> None:
    """The counter holds count.capture only: the count screens open, the review, period, case,
    adjustment and settings screens do not."""
    w = count_world
    w.receive(w.batch_a, "5")
    counter = signed_in(w.counter, password, frozen_clock)
    page(counter, "/counts/", "counts")
    page(counter, "/counts/new/", "count_start")
    count = w.count({w.batch_a: "4"})
    for url in (
        "/stock/adjust/",
        f"/counts/{count.pk}/review/",
        f"/counts/{count.pk}/set-aside/",
        "/cases/",
        f"/cases/{DiscrepancyCase.objects.get().pk}/",
        "/settings/item-mode/",
    ):
        assert counter.get(url).status_code == 403, url
        assert counter.post(url, {"version": "1"}).status_code == 403, url
    assert ledger.on_hand(w.batch_a, w.pharmacy) == D(5)


def test_the_period_and_case_steps_need_their_own_capabilities(
    period_world: CountWorld, password: str, frozen_clock: Clock
) -> None:
    """Gate G05-18: a stock.adjust-only person does not open the period pages, and a
    case.notify-only person does not open the cause and close steps."""
    w = period_world
    frozen_clock.current = day(10, 1)
    _, closing = _period(w, frozen_clock)
    period = w.period(closing)
    case = DiscrepancyCase.objects.get()
    adjuster = signed_in(
        make_person("syn-adjust-only", ["stock.read", "stock.adjust"], frozen_clock.now()),
        password, frozen_clock,
    )  # fmt: skip
    for url in (f"/counts/periods/{period.pk}/", f"/counts/periods/{period.pk}/boundary/",
                f"/counts/periods/{period.pk}/post/"):  # fmt: skip
        assert adjuster.get(url).status_code == 403, url
        assert adjuster.post(url, {"key": str(uuid.uuid4())}).status_code == 403, url
    notifier = signed_in(
        make_person("syn-notify-only", ["catalogue.read", "case.notify"], frozen_clock.now()),
        password, frozen_clock,
    )  # fmt: skip
    page(notifier, f"/cases/{case.pk}/", "case")
    for url in (f"/cases/{case.pk}/cause/", f"/cases/{case.pk}/close/"):
        assert notifier.get(url).status_code == 403, url
        assert notifier.post(url, {"version": str(case.version)}).status_code == 403, url
    assert not BoundaryAssignment.objects.exists()
    case.refresh_from_db()
    assert case.status == "open"


def test_a_reviewer_without_stock_adjust_reaches_an_agreeing_period(
    period_world: CountWorld, password: str, frozen_clock: Clock
) -> None:
    """Gate G05-08: the counts list links a saved count to its period for a reviewer who may
    not adjust stock, so a period that agrees (no case) is still reachable."""
    w = period_world
    frozen_clock.current = day(10, 1)
    w.receive(w.batch_a, "10")
    w.count({w.batch_a: "10"})
    frozen_clock.current = day(10, 8)
    closing = w.count({w.batch_a: "10"})
    assert not DiscrepancyCase.objects.exists()
    coordinator = signed_in(
        make_person("syn-coordinator", ["catalogue.read", "count.capture",
                                        "reconciliation.review"], frozen_clock.now()),
        password, frozen_clock,
    )  # fmt: skip
    html = page(coordinator, "/counts/", "counts")
    assert f'href="/counts/periods/{w.period(closing).pk}/"' in html
    html = page(coordinator, f"/counts/periods/{w.period(closing).pk}/", "period")
    assert "Quantities agree" in html


# --- a count through the screens (SYN-01) -------------------------------------------------------


def test_syn01_through_the_screens(
    count_world: CountWorld, password: str, frozen_clock: Clock
) -> None:
    w = count_world
    w.receive(w.batch_a, "75")
    counter = signed_in(w.counter, password, frozen_clock)
    reviewer = signed_in(w.reviewer, password, frozen_clock)
    count = start(counter, w)
    html = page(counter, f"/counts/{count.pk}/", "count_observe")
    assert not re.search(r"75", re.sub(r"<[^>]*>", " ", html)), "no book while counting"
    with pytest.raises(ClinicError) as refused:  # the gate holds
        w.issue.issue("3")
    assert refused.value.code is ErrorCode.COUNT_IN_PROGRESS
    w.abandon_refused_issues()
    observe(counter, count, w, "73")
    page(counter, f"/counts/{count.pk}/", "count_observe")
    assert save(counter, count) == "/counts/"
    frozen_clock.advance(minutes=10)
    w.issue.issue("3")
    html = page(counter, "/counts/", "counts")
    assert counter.get(f"/counts/{count.pk}/review/").status_code == 403
    html = page(reviewer, f"/counts/{count.pk}/review/", "count_review")
    assert "Book at the count" in html and "-2" in html
    posted_page = reviewer.post(
        f"/counts/{count.pk}/review/", {"key": str(uuid.uuid4()), "note": ""}
    )
    assert posted_page.status_code == 200
    assert "the cause stays unresolved" in posted_page.content.decode()
    assert ledger.on_hand(w.batch_a, w.pharmacy) == D(70)
    html = page(reviewer, f"/counts/{count.pk}/review/", "count_review")
    assert "Already posted." in html


def test_the_person_who_saved_sees_why_they_cannot_apply(
    count_world: CountWorld, password: str, frozen_clock: Clock
) -> None:
    w = count_world
    w.receive(w.batch_a, "10")
    reviewer = signed_in(w.reviewer, password, frozen_clock)
    count = start(reviewer, w)
    observe(reviewer, count, w, "9")
    assert save(reviewer, count) == f"/counts/{count.pk}/review/"
    html = page(reviewer, f"/counts/{count.pk}/review/", "count_review")
    assert "a second person applies them" in html
    assert ledger.on_hand(w.batch_a, w.pharmacy) == D(10)


def test_cancel_through_the_screen(
    count_world: CountWorld, password: str, frozen_clock: Clock
) -> None:
    w = count_world
    counter = signed_in(w.counter, password, frozen_clock)
    count = start(counter, w)
    page(counter, f"/counts/{count.pk}/cancel/", "count_cancel")
    count.refresh_from_db()
    posted(counter, f"/counts/{count.pk}/cancel/",
           {"version": str(count.version), "reason": "SYN started by mistake"})  # fmt: skip
    count.refresh_from_db()
    assert count.status == "abandoned"
    w.receive(w.batch_a, "1")  # the gate is released: a posting goes through
    assert ledger.on_hand(w.batch_a, w.pharmacy) == D(1)


# --- a period, a boundary line, a case -------------------------------------------------------


def _period(w: CountWorld, clock: Clock) -> tuple[Count, Count]:
    w.receive(w.batch_a, "30")
    opening = w.count({w.batch_a: "30"})
    clock.current = day(10, 7, 20)
    for dom in (2, 3, 4):
        w.bill(local(10, dom), "1")
    clock.current = day(10, 8)
    closing = w.count({w.batch_a: "25"})
    w.bill(local(10, 8), "1")  # dated on the closing count day: a boundary line
    return opening, closing


def test_a_period_through_the_screens_holds_its_bills(
    period_world: CountWorld, password: str, frozen_clock: Clock
) -> None:
    w = period_world
    frozen_clock.current = day(10, 1)
    _, closing = _period(w, frozen_clock)
    reviewer = signed_in(w.reviewer, password, frozen_clock)
    period = w.period(closing)
    html = page(reviewer, f"/counts/periods/{period.pk}/", "period")
    assert "Incomplete" in html and "Assign boundary lines" in html
    html = page(reviewer, f"/counts/periods/{period.pk}/boundary/", "period_boundary")
    open_line = periods.compute(period).boundary_open[0]
    posted(reviewer, f"/counts/periods/{period.pk}/boundary/",
           {"line": str(open_line.pk), "key": str(uuid.uuid4()), "action": "this"})  # fmt: skip
    assert BoundaryAssignment.objects.get().side == "before"
    rec = periods.compute(period)
    figures = (rec.figures.opening, rec.figures.closing, rec.figures.usage, rec.figures.billed,
               rec.figures.unmatched, rec.outcome, period.mode)  # fmt: skip
    assert figures == (D(30), D(25), D(5), D(4), D(1), "unbilled_usage", "count_derived")
    html = page(reviewer, f"/counts/periods/{period.pk}/", "period")
    assert "Ready for review" in html
    response = reviewer.post(
        f"/counts/periods/{period.pk}/", {"key": str(uuid.uuid4()), "note": ""}
    )
    assert response.status_code == 200 and "Acknowledged RCN-" in response.content.decode()
    # The bill held by the assignment and the review cannot be reversed from its document page.
    bill = PostedDocument.objects.get(pk=open_line.document_id)
    html = reviewer.get(f"/history/{bill.pk}/").content.decode()
    assert "BLA-" in html and "RCN-" in html
    # The command's refusal (operations/reversal.py, DEPENDENT_POSTINGS), not the page's static
    # list of dependents ("...rely on this document; reverse them first:"), which the GET shows.
    refusal = re.compile(r"Later postings rely on this document: [^<]*BLA-[^<]*RCN-|"
                         r"Later postings rely on this document: [^<]*RCN-[^<]*BLA-")  # fmt: skip
    assert not refusal.search(html)
    # A complete, valid reversal request (gate G05-09): the reversal runs and is refused.
    request = {"key": str(uuid.uuid4()), "reason": "SYN", "confirm": "on", "expected": "posted"}
    response = reviewer.post(f"/history/{bill.pk}/", request)
    text = response.content.decode()
    assert refusal.search(text), text[:3000]
    assert 'id="error-summary"' in text and "This could not be done:" in text
    assert not PostedDocument.objects.filter(reversal_of=bill).exists()


def test_a_case_through_the_screens(
    period_world: CountWorld, password: str, frozen_clock: Clock
) -> None:
    w = period_world
    frozen_clock.current = day(10, 1)
    w.receive(w.batch_a, "30")
    w.count({w.batch_a: "30"})
    frozen_clock.current = day(10, 7, 20)
    for dom in (2, 3):
        w.bill(local(10, dom), "1")
    missing = w.bill(local(10, 5), "1", bill_type="missing_medicine")
    frozen_clock.current = day(10, 8)
    w.count({w.batch_a: "25"})
    case = DiscrepancyCase.objects.get(source="period")
    assert case.quantity == D(3)  # implied usage 5, two ordinary bills; the missing one is not Bq
    reviewer = signed_in(w.reviewer, password, frozen_clock)
    page(reviewer, "/cases/", "cases")
    page(reviewer, f"/cases/{case.pk}/", "case")
    for suffix, screen in (("notify", "case_notify"), ("link", "case_link"),
                           ("cause", "case_cause"), ("close", "case_close")):  # fmt: skip
        page(reviewer, f"/cases/{case.pk}/{suffix}/", screen)

    def version() -> str:
        case.refresh_from_db()
        return str(case.version)

    posted(reviewer, f"/cases/{case.pk}/notify/",
           {"version": version(), "recipients": "SYN Coordinator", "note": ""})  # fmt: skip
    posted(reviewer, f"/cases/{case.pk}/link/", {"version": version(), "kind": "bill",
                                                 "bill_line": str(missing.pk), "document": "",
                                                 "note": ""})  # fmt: skip
    posted(reviewer, f"/cases/{case.pk}/cause/", {"version": version(), "cause": "count_error",
                                                  "evidence": "", "cash_explanation": "unknown",
                                                  "note": ""})  # fmt: skip
    case.refresh_from_db()
    assert (case.bill_track, case.cause_status, case.cash_explanation) == (
        "linked", "reported", "unknown")  # fmt: skip
    response = reviewer.post(
        f"/cases/{case.pk}/close/", {"version": version(), "outcome": "resolved", "reason": ""}
    )
    assert response.status_code == 200, "resolved without a supported cause is refused"
    case.refresh_from_db()
    assert case.status == "open"
    posted(
        reviewer,
        f"/cases/{case.pk}/close/",
        {"version": version(), "outcome": "closed_unexplained", "reason": "SYN not traced"},
    )
    case.refresh_from_db()
    assert case.status == "closed_unexplained"
    assert CaseEvent.objects.filter(case=case, kind="notified").count() == 1
    html = page(reviewer, f"/cases/{case.pk}/", "case")
    assert "Closed unexplained" in html


# --- adjustments and item mode ----------------------------------------------------------------


def test_an_expiry_adjustment_by_a_maker_and_a_second_person(
    count_world: CountWorld, password: str, frozen_clock: Clock
) -> None:
    w = count_world
    w.receive(w.batch_a, "10")
    maker = signed_in(w.reviewer, password, frozen_clock)
    second = signed_in(w.second_reviewer, password, frozen_clock)
    page(maker, "/stock/adjust/", "adjust")
    location = posted(maker, "/stock/adjust/", {
        "reason": "expiry_disposal", "holding": f"{w.batch_a.pk}:{w.pharmacy.pk}",
        "quantity": "2", "evidence": "SYN expiry check sheet 12",
    })  # fmt: skip
    draft = AdjustmentDraft.objects.get()
    assert location == f"/stock/adjust/{draft.pk}/"
    html = page(maker, location, "adjust_review")
    assert "a second person posts" in html
    page(second, location, "adjust_review")
    posted(second, location, {"key": str(uuid.uuid4()), "version": str(draft.version), "note": ""})
    assert ledger.on_hand(w.batch_a, w.pharmacy) == D(8)
    assert "Posted ADJ-" in page(second, location, "adjust_review")


def test_item_mode_through_the_screen(
    count_world: CountWorld, password: str, frozen_clock: Clock
) -> None:
    w = count_world
    poster = signed_in(w.issue.stock.poster, password, frozen_clock)
    page(poster, "/settings/item-mode/", "item_mode")
    posted(poster, "/settings/item-mode/", {
        "item": str(w.item.pk), "mode": "count_derived", "variance_review_level": "5",
        "expected": ""})  # fmt: skip
    w.item.refresh_from_db()
    assert (w.item.reconciliation_mode, w.item.variance_review_level) == ("count_derived", D(5))
    html = page(poster, "/settings/item-mode/", "item_mode")
    assert "Count-derived, variance review level 5" in html


# --- gate review round 1: breadcrumbs, refusals shown, error keys (G05-15, G05-16) ------------


def _crumbs(html: str) -> list[str]:
    nav = re.search(r'<nav class="breadcrumb".*?</nav>', html, re.S)
    assert nav is not None
    return [re.sub(r"<[^>]*>", "", item).strip() for item in re.findall(r"<li>(.*?)</li>", nav[0])]


def test_g15_breadcrumbs_follow_the_forest(
    count_world: CountWorld, password: str, frozen_clock: Clock
) -> None:
    w = count_world
    w.receive(w.batch_a, "10")
    count = w.count({w.batch_a: "9"})
    reviewer = signed_in(w.reviewer, password, frozen_clock)
    html = page(reviewer, "/stock/adjust/", "adjust")
    assert _crumbs(html) == ["Stock", "Returns and expiry", "Expiry or damage adjustment"]
    assert 'href="/stock/returns/"' in html
    html = page(reviewer, f"/counts/{count.pk}/review/", "count_review")
    assert _crumbs(html) == ["Counts", "Count review and adjustment"]
    html = page(reviewer, f"/counts/{count.pk}/set-aside/", "count_set_aside")
    assert _crumbs(html) == ["Counts", "Count review and adjustment", "Set aside"]
    poster = signed_in(w.issue.stock.poster, password, frozen_clock)
    html = page(poster, "/settings/item-mode/", "item_mode")
    assert _crumbs(html)[-2:] == ["Settings", "Item mode and variance review level"]


def test_g16_whoever_entered_an_observation_sees_why_they_cannot_apply(
    count_world: CountWorld, password: str, frozen_clock: Clock
) -> None:
    w = count_world
    w.receive(w.batch_a, "10")
    count = w.start(w.reviewer)
    w.observe(count, w.batch_a, "9", user=w.reviewer)
    w.save(count, user=w.counter)  # another person pressed Save
    reviewer = signed_in(w.reviewer, password, frozen_clock)
    html = page(reviewer, f"/counts/{count.pk}/review/", "count_review")
    assert "You entered or saved these observations" in html
    response = reviewer.post(f"/counts/{count.pk}/review/", {"key": str(uuid.uuid4())})
    text = response.content.decode()
    assert response.status_code == 200
    assert "Error:</strong> Maker and reviewer stay separate" in text
    assert ledger.on_hand(w.batch_a, w.pharmacy) == D(10)


def test_g16_a_maker_posting_their_own_adjustment_sees_the_refusal(
    count_world: CountWorld, password: str, frozen_clock: Clock
) -> None:
    w = count_world
    w.receive(w.batch_a, "10")
    reviewer = signed_in(w.reviewer, password, frozen_clock)
    location = posted(reviewer, "/stock/adjust/", {
        "reason": "expiry_disposal", "holding": f"{w.batch_a.pk}:{w.pharmacy.pk}",
        "quantity": "1", "evidence": "SYN expiry check sheet 3"})  # fmt: skip
    draft = AdjustmentDraft.objects.get()
    response = reviewer.post(location, {"key": str(uuid.uuid4()), "version": str(draft.version)})
    text = response.content.decode()
    assert response.status_code == 200
    assert "Error:</strong> Maker and reviewer stay separate" in text
    assert ledger.on_hand(w.batch_a, w.pharmacy) == D(10)


def test_g16_a_service_error_lands_on_the_field_it_names(
    count_world: CountWorld, password: str, frozen_clock: Clock
) -> None:
    w = count_world
    w.receive(w.batch_a, "10")
    counter = signed_in(w.counter, password, frozen_clock)
    count = start(counter, w)
    count.refresh_from_db()
    response = counter.post(f"/counts/{count.pk}/", {
        "version": str(count.version), "line": f"{w.batch_a.pk}:{w.pharmacy.pk}",
        "observed": "9", "method": "counted_by", "observer_name": ""})  # fmt: skip
    text = response.content.decode()
    assert response.status_code == 200
    assert 'id="id_observer_name_error"' in text  # "observer" from the service is this field


def test_g11_a_case_whose_count_was_set_aside_is_marked(
    count_world: CountWorld, password: str, frozen_clock: Clock
) -> None:
    w = count_world
    w.receive(w.batch_a, "10")
    count = w.count({w.batch_a: "9"})  # a first count: a count case for 1
    periods.set_aside(w.ctx(w.reviewer).authority, count.pk, reason="SYN wrong shelf")
    case = DiscrepancyCase.objects.get()
    assert case.status == "open"  # annotated, not closed
    reviewer = signed_in(w.reviewer, password, frozen_clock)
    assert "(count set aside)" in page(reviewer, "/cases/", "cases")
    assert "was set aside" in page(reviewer, f"/cases/{case.pk}/", "case")


def test_g05_r2_set_aside_is_offered_only_when_the_command_would_accept_it(
    count_world: CountWorld, password: str, frozen_clock: Clock
) -> None:
    w = count_world
    w.receive(w.batch_a, "10")
    before = frozen_clock.now()
    frozen_clock.advance(minutes=5)
    stale = w.count({w.batch_a: "9"})
    frozen_clock.advance(minutes=5)
    w.receive(w.batch_a, "1", occurred_at=before)  # a late entry: the count is stale
    reviewer = signed_in(w.reviewer, password, frozen_clock)
    url = f"/counts/{stale.pk}/review/"
    assert f"/counts/{stale.pk}/set-aside/" in page(reviewer, url, "count_review")
    frozen_clock.advance(minutes=5)
    w.count({w.batch_a: "10"})  # a recount: the stale count is no longer the latest
    html = page(reviewer, url, "count_review")
    assert f"/counts/{stale.pk}/set-aside/" not in html
    assert "set the later count aside first" in html
