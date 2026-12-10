"""Who sees which issue, and where the breadcrumbs and links of S04 pages lead (S04 root gate,
G04-05 and G04-06).

Breadcrumbs and related links climb only through screens the viewer may open in their own
tree (the UI track rule); someone else's posted issue follows S02's visibility rule
(``audit.read`` for stock documents), while the poster always sees their own. The pending
list is shared by everyone who works it, but its rows link to an issue, and show a non-sale use
note, only for a viewer who may open that issue (round 2, Y1; D04-30).
"""

from __future__ import annotations

import pytest
from django.test import Client

from clinic.identity import services as identity
from clinic.identity.capabilities import BUNDLES
from clinic.identity.models import User
from clinic.identity.testing import Clock
from clinic.issuing.models import IssueDraft
from clinic.issuing.testing import IssueWorld, make_counter
from clinic.issuing.tests.test_issue_screens import page, signed_in

pytestmark = pytest.mark.django_db


def _person(username: str, bundle: str, clock: Clock) -> User:
    user, _ = identity.console_bootstrap(
        username,
        "SYN " + username.removeprefix("syn-").title(),
        list(BUNDLES[bundle]),
        reason="synthetic S04 test",
        at=clock.now(),
    )
    return user


NOTE = "SYN dressing tray restock"


@pytest.fixture
def posted(issue_world: IssueWorld) -> IssueDraft:
    """Two issues posted by the first counter clerk: one pending a bill (returned) and one
    non-sale use with a note."""
    w = issue_world
    w.receive(w.batch_a, "5")
    outcome = w.issue("1")
    w.issue("1", purpose="clinic_use", note=NOTE, pending="non_sale")
    return IssueDraft.objects.get(posted_document_id=outcome.document_id)


def _hrefs(html: str) -> set[str]:
    return {part.split('"', 1)[0] for part in html.split('href="')[1:]}


def _every_link_opens(client: Client, url: str, html: str) -> None:
    for link in _hrefs(html):
        if link.startswith("/") and not link.startswith(("/static/", "/accounts/")):
            assert client.get(link).status_code in (200, 302), (url, link)


def _first_clerks_numbers() -> list[str]:
    return [
        draft.posted_document.number  # type: ignore[union-attr]
        for draft in IssueDraft.objects.filter(status="posted").select_related("posted_document")
    ]


def test_a_finance_operator_on_the_pending_list_gets_no_link_to_the_issue_screens(
    posted: IssueDraft, password: str, frozen_clock: Clock
) -> None:
    """``reference.record`` alone opens UI-16 and Bills, not Issue (UI-14)."""
    client = signed_in(_person("syn-finance", "finance_operator", frozen_clock), password,
                       frozen_clock)  # fmt: skip
    html = page(client, "/issue/pending/", "pending_references")
    links = _hrefs(html)
    assert "/issue/" not in links
    assert "/bills/" in links
    assert not any(link.endswith("/posted/") for link in links), links
    for number in _first_clerks_numbers():
        assert number in html  # the shared list shows every pending issue
    assert NOTE not in html
    _every_link_opens(client, "/issue/pending/", html)
    assert client.get("/issue/").status_code == 403
    html = page(client, "/bills/", "bills")
    assert "/issue/" not in _hrefs(html)


def test_the_doctor_reviewer_sees_every_issue_without_links_to_the_counter_screens(
    posted: IssueDraft, password: str, frozen_clock: Clock
) -> None:
    """``audit.read`` (S02's rule for stock documents) shows another person's issue and the
    whole history; with no ``issue.create`` or ``reference.record``, no crumb or link leads to
    Issue or the pending list."""
    client = signed_in(_person("syn-doctor", "doctor_reviewer", frozen_clock), password,
                       frozen_clock)  # fmt: skip
    number = posted.posted_document.number  # type: ignore[union-attr]
    for url, screen in [
        ("/issue/history/", "issue_history"),
        (f"/issue/{posted.pk}/posted/", "issue_result"),
        (f"/issue/{posted.pk}/acknowledgment/", "issue_acknowledgment"),
    ]:
        html = page(client, url, screen)
        assert number in html, url
        links = _hrefs(html)
        assert "/issue/" not in links and "/issue/pending/" not in links, (url, links)
        assert not any(link.startswith("/operations/") for link in links), (url, links)
        _every_link_opens(client, url, html)
    assert "Everyone&#x27;s" in page(client, "/issue/history/", "issue_history")


def test_another_counter_clerk_sees_only_their_own_issues(
    posted: IssueDraft, issue_world: IssueWorld, password: str, frozen_clock: Clock
) -> None:
    """The counter bundle holds ``stock.read`` but not ``audit.read``: another clerk's issue
    answers like a missing one, and the history lists the viewer's own issues only."""
    w = issue_world
    second = make_counter("syn-counter-2", frozen_clock.now())
    mine = IssueDraft.objects.get(posted_document_id=w.issue("1", user=second).document_id)
    client = signed_in(second, password, frozen_clock)
    for url in (f"/issue/{posted.pk}/posted/", f"/issue/{posted.pk}/acknowledgment/"):
        assert client.get(url).status_code == 403, url
    html = page(client, "/issue/history/", "issue_history")
    assert posted.posted_document.number not in html  # type: ignore[union-attr]
    assert mine.posted_document.number in html  # type: ignore[union-attr]
    assert "Your own" in html
    html = page(client, f"/issue/{mine.pk}/posted/", "issue_result")
    assert f"/operations/{mine.post_key}/" in _hrefs(html)
    first = signed_in(w.counter, password, frozen_clock)
    page(first, f"/issue/{posted.pk}/posted/", "issue_result")


def test_the_pending_list_is_shared_but_links_and_notes_only_what_the_viewer_may_open(
    posted: IssueDraft, issue_world: IssueWorld, password: str, frozen_clock: Clock
) -> None:
    """A second counter clerk works the same end-of-day list: the first clerk's pending issues
    are listed by number, item, quantity and reason, without a link to them and without the
    use note; the second clerk's own issue links to its page. Every link on the list opens."""
    w = issue_world
    second = make_counter("syn-counter-2", frozen_clock.now())
    mine = IssueDraft.objects.get(posted_document_id=w.issue("1", user=second).document_id)
    client = signed_in(second, password, frozen_clock)
    html = page(client, "/issue/pending/", "pending_references")
    links = _hrefs(html)
    assert f"/issue/{posted.pk}/posted/" not in links
    assert f"/issue/{mine.pk}/posted/" in links
    assert posted.posted_document.number in html  # type: ignore[union-attr]
    assert NOTE not in html
    _every_link_opens(client, "/issue/pending/", html)
    first = signed_in(w.counter, password, frozen_clock)
    html = page(first, "/issue/pending/", "pending_references")
    assert NOTE in html and f"/issue/{posted.pk}/posted/" in _hrefs(html)
    assert f"/issue/{mine.pk}/posted/" not in _hrefs(html)


def test_issue_history_is_refused_without_issue_create_or_audit_read(
    posted: IssueDraft, password: str, frozen_clock: Clock
) -> None:
    client = Client()
    assert client.get("/issue/history/").status_code == 302  # anonymous: to sign in
    finance = signed_in(_person("syn-finance", "finance_operator", frozen_clock), password,
                        frozen_clock)  # fmt: skip
    assert finance.get("/issue/history/").status_code == 403
    assert finance.get(f"/issue/{posted.pk}/posted/").status_code == 403
