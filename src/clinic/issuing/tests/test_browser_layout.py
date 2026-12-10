"""Every S04 screen at 375 and 1280 pixels in headless Chromium (USER-19 dependency), with the
UI track's measurements: no horizontal scroll or content past the edge, the registered regions
only, at most four fields per step, a visible heading, stacked table cells on a phone.

Same limits as the UI track's check: one engine, two widths, page loads only, pages served from
Django's rendered HTML by request interception; layout evidence, not usability evidence.
"""

from __future__ import annotations

from typing import Any

import pytest

from clinic.identity.testing import Clock
from clinic.issuing.models import BillEntryDraft
from clinic.issuing.testing import IssueWorld
from clinic.issuing.tests.test_issue_screens import signed_in, step1, step2
from clinic.ui.screens import BY_KEY
from clinic.ui.tests.test_browser_layout import CSS, HOST, WIDTHS, _launch, browser_problems

pytestmark = pytest.mark.django_db


def test_every_issuing_screen_fits_phone_and_laptop_width_in_a_real_browser(
    full_capture: IssueWorld, password: str, frozen_clock: Clock
) -> None:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:  # pragma: no cover - the dependency is locked in the dev group
        pytest.fail("The playwright package is missing: run uv sync --locked.", pytrace=False)

    w = full_capture
    w.receive(w.batch_a, "5")
    w.receive(w.batch_b, "10")
    client = signed_in(w.counter, password, frozen_clock)
    posted = step1(client, w, "7")
    assert step2(client, posted, frozen_clock, kind="unknown").status_code == 302
    draft = step1(client, w, "2")
    entry = w.bill_entry(book="SYN-BOOK-C", number="0300")
    empty = BillEntryDraft.objects.create(
        created_by=w.counter, created_at=frozen_clock.now(), updated_at=frozen_clock.now(),
        source_type="bill_book", book="SYN-BOOK-D", number="0400",
    )  # fmt: skip
    addresses = {
        "/issue/": "issue",
        f"/issue/?item={w.item.pk}": "issue",
        f"/issue/{draft.pk}/": "issue_edit",
        f"/issue/{draft.pk}/reference/": "issue_reference",
        f"/issue/{draft.pk}/abandon/": "issue_abandon",
        f"/issue/{posted.pk}/posted/": "issue_result",
        f"/issue/{posted.pk}/acknowledgment/": "issue_acknowledgment",
        "/issue/history/": "issue_history",
        "/issue/pending/": "pending_references",
        "/bills/": "bills",
        "/bills/new/": "bill_source",
        f"/bills/{entry.pk}/1/": "bill_source",
        f"/bills/{empty.pk}/2/": "bill_details",
        f"/bills/{entry.pk}/3/": "bill_lines",
        f"/bills/{entry.pk}/abandon/": "bill_abandon",
    }
    pages: dict[str, tuple[str, tuple[str, ...]]] = {}
    for address, key in addresses.items():
        response = client.get(address)
        assert response.status_code == 200, address
        pages[address] = (response.content.decode(), BY_KEY[key].regions)
    stylesheet = CSS.read_bytes()
    problems: list[str] = []
    served = 0

    def serve(route: Any) -> None:
        nonlocal served
        path = route.request.url.removeprefix(HOST)
        if path.startswith("/static/clinic/app.css"):
            route.fulfill(status=200, content_type="text/css", body=stylesheet)
        elif path in pages:
            served += 1
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=pages[path][0])
        else:
            route.fulfill(status=404, content_type="text/plain", body="")

    with sync_playwright() as playwright:
        browser = _launch(playwright)
        try:
            for width in WIDTHS:
                context = browser.new_context(viewport={"width": width, "height": 900})
                page = context.new_page()
                page.route("**/*", serve)
                for path, (_html, regions) in pages.items():
                    page.goto(HOST + path)
                    problems += browser_problems(page, f"{width}px {path}", width, regions)
                context.close()
        finally:
            browser.close()
    assert served == len(pages) * len(WIDTHS)
    assert not problems, "\n".join(problems)
