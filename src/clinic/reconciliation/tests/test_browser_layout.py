"""Every S05 screen at 375 and 1280 pixels in headless Chromium (T19, USER-19 dependency), with the
UI track's measurements: no horizontal scroll or content past the edge, the registered regions
only, at most four fields per step, a visible heading, stacked table cells on a phone. Besides
the ordinary state of each of the 18 screens, the empty lists, two refusals shown on the page
and two posted states are rendered too (gate G05-18; served under ``?state=`` addresses).

Same limits as the UI track's check: one engine, two widths, page loads only, pages served from
Django's rendered HTML by request interception; layout evidence, not usability evidence.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from clinic.identity.testing import Clock, sign_in_client
from clinic.issuing.tests.test_issue_screens import signed_in
from clinic.reconciliation import adjustments, counts, periods
from clinic.reconciliation.models import DiscrepancyCase
from clinic.reconciliation.testing import CountWorld, day, local
from clinic.ui.screens import BY_KEY
from clinic.ui.tests.test_browser_layout import CSS, HOST, WIDTHS, _launch, browser_problems
from clinic.ui.tests.test_screens import check_page

pytestmark = pytest.mark.django_db


def test_every_reconciliation_screen_fits_phone_and_laptop_width_in_a_real_browser(
    period_world: CountWorld, password: str, frozen_clock: Clock
) -> None:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:  # pragma: no cover - the dependency is locked in the dev group
        pytest.fail("The playwright package is missing: run uv sync --locked.", pytrace=False)

    w = period_world
    frozen_clock.current = day(10, 1)
    early = signed_in(w.reviewer, password, frozen_clock)  # before any count, case or draft
    states: dict[str, tuple[str, str]] = {}
    for address, key in (
        ("/counts/", "counts"),
        ("/cases/", "cases"),
        ("/stock/adjust/", "adjust"),
    ):
        response = early.get(address)
        assert response.status_code == 200, address
        states[f"{address}?state=empty"] = (response.content.decode(), key)
    w.receive(w.batch_a, "30")
    w.count({w.batch_a: "30"})
    frozen_clock.current = day(10, 7, 20)
    for dom in (2, 3):
        w.bill(local(10, dom), "1")
    frozen_clock.current = day(10, 8)
    closing = w.count({w.batch_a: "25"})
    w.bill(local(10, 8), "1")  # a boundary line
    period = w.period(closing)
    case = DiscrepancyCase.objects.get(source="period")
    # After the observation: a draft made at or before it would make the count stale once
    # posted (gate G05-01).
    frozen_clock.advance(minutes=1)
    draft = adjustments.prepare(
        w.ctx(w.reviewer).authority, reason="expiry_disposal", batch=w.batch_a,
        location=w.pharmacy, quantity="1", evidence="SYN expiry check sheet 12",
    )  # fmt: skip
    in_progress = w.start(w.counter)
    assert periods.compute(period).boundary_open
    reviewer = sign_in_client(w.reviewer, password, frozen_clock)  # enrolled above; a week later
    poster = signed_in(w.issue.stock.poster, password, frozen_clock)
    addresses: dict[str, tuple[Any, str]] = {
        "/stock/adjust/": (reviewer, "adjust"),
        f"/stock/adjust/{draft.pk}/": (reviewer, "adjust_review"),
        "/counts/": (reviewer, "counts"),
        "/counts/new/": (reviewer, "count_start"),
        f"/counts/{in_progress.pk}/": (reviewer, "count_observe"),
        f"/counts/{in_progress.pk}/cancel/": (reviewer, "count_cancel"),
        f"/counts/{closing.pk}/review/": (reviewer, "count_review"),
        f"/counts/{closing.pk}/set-aside/": (reviewer, "count_set_aside"),
        f"/counts/periods/{period.pk}/": (reviewer, "period"),
        f"/counts/periods/{period.pk}/boundary/": (reviewer, "period_boundary"),
        f"/counts/periods/{period.pk}/post/": (reviewer, "period_usage"),
        "/cases/": (reviewer, "cases"),
        f"/cases/{case.pk}/": (reviewer, "case"),
        f"/cases/{case.pk}/notify/": (reviewer, "case_notify"),
        f"/cases/{case.pk}/link/": (reviewer, "case_link"),
        f"/cases/{case.pk}/cause/": (reviewer, "case_cause"),
        f"/cases/{case.pk}/close/": (reviewer, "case_close"),
        "/settings/item-mode/": (poster, "item_mode"),
    }
    pages: dict[str, tuple[str, tuple[str, ...]]] = {}
    for address, (client, key) in addresses.items():
        response = client.get(address)
        assert response.status_code == 200, address
        check_page(response.content.decode(), BY_KEY[key].regions)
        pages[address] = (response.content.decode(), BY_KEY[key].regions)
    # Refusals shown on the page: the maker posting their own adjustment, a stale boundary line.
    review_url = f"/stock/adjust/{draft.pk}/"
    response = reviewer.post(review_url, {"key": str(uuid.uuid4()), "version": draft.version})
    assert "Error:</strong>" in response.content.decode()
    states[f"{review_url}?state=error"] = (response.content.decode(), "adjust_review")
    boundary_url = f"/counts/periods/{period.pk}/boundary/"
    response = reviewer.post(boundary_url, {"line": str(uuid.uuid4()), "action": "this"})
    assert "Error:</strong>" in response.content.decode()
    states[f"{boundary_url}?state=error"] = (response.content.decode(), "period_boundary")
    # Posted states: the adjustment posted by a second person, the period acknowledged.
    in_progress.refresh_from_db()
    counts.cancel(w.ctx(w.counter).authority, in_progress.pk, in_progress.version, reason="SYN")
    adjustments.post(
        w.ctx(w.second_reviewer), key=uuid.uuid4(), draft_id=draft.pk, version=draft.version
    )
    states[f"{review_url}?state=posted"] = (reviewer.get(review_url).content.decode(),
                                            "adjust_review")  # fmt: skip
    for line in periods.compute(period).boundary_open:
        periods.assign_boundary(
            w.ctx(w.reviewer), key=uuid.uuid4(), bill_line_id=line.pk, count_id=closing.pk,
            side="before",
        )  # fmt: skip
    period_url = f"/counts/periods/{period.pk}/"
    response = reviewer.post(period_url, {"key": str(uuid.uuid4()), "note": ""})
    assert "Acknowledged RCN-" in response.content.decode()
    states[f"{period_url}?state=acknowledged"] = (response.content.decode(), "period")
    for address, (html, key) in states.items():
        check_page(html, BY_KEY[key].regions)
        pages[address] = (html, BY_KEY[key].regions)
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
