"""S09 pages: every address in its states, the four-region audit, the browser layout at phone and
laptop width (T19, T23), the page without its stylesheet, and no client-side computation.

States covered: empty (nothing recorded), populated (stock, suppliers, cash, expenses, a count
period and a case, a saved delivery check), partial coverage (unknown cost and unknown expiry,
policy unknown) and the restricted viewer (stock only, no export grant, the refusal page).
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable
from datetime import date
from typing import Any

import pytest
from django.test import Client

from clinic.finance import cash
from clinic.finance.supplier_testing import SupplierWorld
from clinic.operations.testing import lcu
from clinic.reporting import registry
from clinic.reporting.testing import day
from clinic.ui.screens import BY_KEY
from clinic.ui.tests.test_browser_layout import CSS, HOST, WIDTHS, _launch, browser_problems
from clinic.ui.tests.test_screens import audit, check_page

pytestmark = pytest.mark.django_db

DOCTOR = ["report.stock", "report.finance", "audit.read", "data.export", "payroll.read"]
STOCK_ONLY = ["report.stock", "stock.read"]
PAGES = {
    "/overview/": "overview",
    "/overview/review/": "overview_review",
    "/overview/stock/": "overview_stock",
    "/overview/purchasing/": "overview_purchasing",
    "/overview/money/": "overview_money",
    "/history/export/": "export",
}


APP_SCRIPT = '<script src="/static/clinic/app.js"></script>'


def without_app_script(html: str) -> str:
    """The page without its one allowed script (theme switch and password rules, base.html), so
    any other script still fails; nothing on a report is computed in the browser."""
    return html.replace(APP_SCRIPT, "", 1).lower()


def addresses() -> dict[str, str]:
    registry.get("on-hand")
    found = dict(PAGES)
    for key, metric in registry.REGISTRY.items():
        found[f"/reports/{key}/"] = "report"
        if metric.transactions:
            found[f"/reports/{key}/?view=transactions"] = "report"
        if metric.exportable:
            found[f"/history/export/?metric={key}"] = "export"
    return found


def fetch(client: Client) -> dict[str, tuple[str, tuple[str, ...]]]:
    pages: dict[str, tuple[str, tuple[str, ...]]] = {}
    for address, key in addresses().items():
        response = client.get(address)
        if response.status_code == 403:
            pages[address] = (response.content.decode(), BY_KEY["error"].regions)
            continue
        assert response.status_code == 200, (address, response.content[:300])
        pages[address] = (response.content.decode(), BY_KEY[key].regions)
    return pages


def populate(world: SupplierWorld) -> None:
    world.at = world.cash.at = day(11, 3)
    world.fund(2_000)
    world.receive(
        "100", "20", expiry=None
    )  # an unknown expiry and, with no policy, unknown deadlines
    world.receive("40", lot="SYN-LOT-Z", expiry=date(2026, 12, 1))
    cash.post_expense(
        world.cash.ctx(),
        key=uuid.uuid4(),
        expense=cash.ExpenseInput(category_id=world.cash.utilities.pk, payee="SYN Payee",
                                  amount=lcu(50)),
    )  # fmt: skip


@pytest.fixture
def populated(supplier_world: SupplierWorld, frozen_clock: Any) -> SupplierWorld:
    populate(supplier_world)
    frozen_clock.current = day(11, 10)
    return supplier_world


# --- the static audit: regions, labels, landmarks, no scripts ---


def test_every_page_is_within_four_regions_labelled_and_script_free_when_empty(
    client_for: Callable[..., Client], frozen_clock: Any
) -> None:
    frozen_clock.current = day(11, 10)
    pages = fetch(client_for(*DOCTOR))
    assert len(pages) >= 30
    for address, (html, regions) in pages.items():
        check_page(html, regions)
        assert "<script" not in without_app_script(html), address  # no client-side totals
        assert 'style="' not in html, address
        for match in re.finditer(r"<(button|a)\b[^>]*>\s*</\1>", html):
            raise AssertionError((address, match.group(0)))


def test_every_page_is_within_four_regions_when_populated_and_partial(
    populated: SupplierWorld, client_for: Callable[..., Client]
) -> None:
    pages = fetch(client_for(*DOCTOR))
    for address, (html, regions) in pages.items():
        check_page(html, regions)
        assert "<script" not in without_app_script(html), address
    valuation = pages["/reports/valuation/"][0]
    assert "Cost unknown" in valuation and "unknown" in valuation  # partial coverage, said plainly
    deadlines = pages["/reports/return-deadlines/"][0]
    assert "Policy unknown" in deadlines


def test_the_restricted_viewer_gets_the_refusal_page_and_a_smaller_overview(
    populated: SupplierWorld, client_for: Callable[..., Client]
) -> None:
    client = client_for(*STOCK_ONLY)
    pages = fetch(client)
    for html, regions in pages.values():
        check_page(html, regions)
    assert "Money" not in re.sub(r"<nav.*?</nav>", "", pages["/overview/"][0], flags=re.S)
    assert client.get("/overview/money/").status_code == 403
    assert client.get("/history/export/").status_code == 403  # no export grant


# --- one page's facts: as of, generated, filters, coverage ---


def test_the_freshness_facts_are_on_every_page_and_say_what_they_mean(
    populated: SupplierWorld, client_for: Callable[..., Client]
) -> None:
    client = client_for(*DOCTOR)
    for address in ("/overview/", "/overview/stock/", "/reports/on-hand/", "/reports/cash-flow/"):
        html = client.get(address).content.decode()
        assert "As of" in html and "2026-11-10" in html, address
        assert "Generated" in html and "Generated (UTC)" in html, address
        assert "Filters applied" in html and "Coverage" in html, address
    # a period report states its interval
    assert "Period" in client.get("/reports/cash-flow/").content.decode()


# --- the page without its stylesheet still reads (a slow connection) ---


def text_of(html: str) -> str:
    """The text inside ``<main>`` (the tag's own attributes and what follows ``</main>`` left
    out), with every tag read as a space."""
    body = html.split("<main", 1)[1].split(">", 1)[1].split("</main>", 1)[0]
    return " ".join(re.sub(r"<[^>]+>", " ", body).split())


def test_a_page_read_without_its_stylesheet_and_scripts_keeps_every_fact(
    populated: SupplierWorld, client_for: Callable[..., Client]
) -> None:
    """A slow connection that delivers only the HTML: the figures, labels and links are all in the
    document text and in reading order; nothing is computed or revealed by a script."""
    html = client_for(*DOCTOR).get("/reports/valuation/").content.decode()
    report = audit(html)
    assert report.h1 == 1 and report.main
    text = text_of(html)
    for needle in (
        "As of",
        "Generated",
        "Filters applied",
        "Coverage",
        "Estimated value",
        "Cost coverage",
    ):
        assert needle in text
    assert text.index("Figures") < text.index("Estimated value") < text.index("Basis:")
    assert (
        "<script" not in without_app_script(html) and "onclick" not in html and "<link" in html
    )  # only the stylesheet


def test_the_browser_check_without_the_stylesheet_reads_the_same_text(
    populated: SupplierWorld, client_for: Callable[..., Client]
) -> None:
    from playwright.sync_api import sync_playwright

    pages = fetch(client_for(*DOCTOR))
    wanted = ["/overview/", "/overview/money/", "/reports/on-hand/", "/reports/supplier-payable/"]
    served: dict[str, str] = {a: pages[a][0] for a in wanted}

    def serve(route: Any) -> None:
        path = route.request.url.removeprefix(HOST)
        if path.startswith("/static/"):
            route.abort()  # the slow connection: the stylesheet never arrives
        elif path in served:
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=served[path])
        else:
            route.fulfill(status=404, body="")

    with sync_playwright() as playwright:
        browser = _launch(playwright)
        try:
            page = browser.new_context(viewport={"width": 375, "height": 800}).new_page()
            page.route("**/*", serve)
            for path in wanted:
                page.goto(HOST + path)
                visible = " ".join(page.inner_text("main").split())
                # the page opens with the same words as the document it was served (G09-14)
                assert visible.split()[:3] == text_of(served[path]).split()[:3], path
                for needle in ("As of", "Generated", "Coverage"):
                    assert needle in visible, (path, needle)
                assert page.locator("main h1").count() == 1
                assert (
                    page.evaluate(
                        "document.querySelectorAll('script:not([src=\"/static/clinic/app.js\"])').length"
                    )
                    == 0
                )
        finally:
            browser.close()


# --- keyboard and touch (T19): real controls only, in a sensible order ---


def test_every_control_is_a_real_focusable_control_with_a_label_and_a_large_target(
    populated: SupplierWorld, client_for: Callable[..., Client]
) -> None:
    pages = fetch(client_for(*DOCTOR))
    for address, (html, _regions) in pages.items():
        report = audit(html)
        assert report.first_link == "#main", address  # keyboard users skip the navigation
        assert not report.problems, (address, report.problems)
    css = CSS.read_text(encoding="utf-8")
    assert "--control-height: 2.75rem" in css  # 44 px touch targets (checked in the browser below)


# --- the browser: phone and laptop width, every page, every state (T19, T23) ---


TARGETS = """
() => [...document.querySelectorAll(
  'main button, main .button, main input:not([type=hidden]), main select'
)].filter((el) => el.getBoundingClientRect().width > 0)
  .filter((el) => el.getBoundingClientRect().height < 43.5)
  .map((el) => el.tagName.toLowerCase() + '.' + el.className)
"""


def render_everything(client: Client) -> dict[str, tuple[str, tuple[str, ...]]]:
    return fetch(client)


def browse(pages: dict[str, tuple[str, tuple[str, ...]]]) -> list[str]:
    from playwright.sync_api import sync_playwright

    stylesheet = CSS.read_bytes()
    problems: list[str] = []

    def serve(route: Any) -> None:
        path = route.request.url.removeprefix(HOST)
        if path.startswith("/static/clinic/app.css"):
            route.fulfill(status=200, content_type="text/css", body=stylesheet)
        elif path in pages:
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=pages[path][0])
        else:
            route.fulfill(status=404, content_type="text/plain", body="")

    with sync_playwright() as playwright:
        browser = _launch(playwright)
        try:
            for width in WIDTHS:
                page = browser.new_context(viewport={"width": width, "height": 900}).new_page()
                page.route("**/*", serve)
                for path, (_html, regions) in pages.items():
                    page.goto(HOST + path)
                    problems += browser_problems(page, f"{width}px {path}", width, regions)
                    small = page.evaluate(TARGETS)
                    problems += [f"{width}px {path}: touch target {item}" for item in small]
        finally:
            browser.close()
    return problems


def test_every_page_fits_phone_and_laptop_width_when_empty(
    client_for: Callable[..., Client], frozen_clock: Any
) -> None:
    frozen_clock.current = day(11, 10)
    problems = browse(render_everything(client_for(*DOCTOR)))
    assert not problems, "\n".join(problems[:20])


def test_every_page_fits_phone_and_laptop_width_when_populated_and_when_restricted(
    populated: SupplierWorld, client_for: Callable[..., Client]
) -> None:
    problems = browse(render_everything(client_for(*DOCTOR)))
    problems += browse(render_everything(client_for(*STOCK_ONLY)))
    assert not problems, chr(10).join(problems[:20])
