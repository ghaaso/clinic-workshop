"""T23 at phone and laptop width, in a real browser (owner decision USER-19, 3 November 2026).

The S01 screens (and the cover and error pages) are rendered by Django as a signed-in
test user, then loaded into headless Chromium at 375 and 1280 pixels, where the test fails on
horizontal overflow, on any rendered region above four or different from the registry, on more
than four visible fields in a form step, and on tables that do not stack at phone width (or stack
at laptop width). Pages are served to the browser by intercepting its requests, so no server,
socket or second database connection is involved and the CSS is the real file.

This needs the Chromium browser: run ``uv run --locked playwright install chromium`` once per
machine (docs/application/development-guide.md). Without it the test FAILS with that instruction;
it is never skipped, because the check counts a skipped test as a failure. A browser run is not a
usability test: no person has used these screens, no screen reader was involved, and fixture text
is synthetic.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from django.test import Client

from clinic.catalogue.models import Item
from clinic.identity.models import CapabilityGrant, User
from clinic.ui.screens import BY_KEY
from clinic.ui.tests.test_screens import s01_pages, world  # noqa: F401 (fixture)

pytestmark = pytest.mark.django_db

WIDTHS = (375, 1280)
PHONE_TABLE_BREAKPOINT = 600
CSS = Path(__file__).resolve().parents[1] / "static" / "clinic" / "app.css"
HOST = "http://testserver"
INSTALL_HINT = (
    "Chromium is not installed for Playwright. Run once on this machine:\n"
    "    uv run --locked playwright install chromium\n"
    "(see docs/application/development-guide.md). This test never skips: the check counts a "
    "skipped test as a failure."
)

MEASURE = """
() => {
  const width = window.innerWidth;
  const shown = (el) => {
    const style = getComputedStyle(el);
    const box = el.getBoundingClientRect();
    return style.display !== 'none' && style.visibility !== 'hidden' && box.width > 0
      && box.height > 0;
  };
  const regions = [...document.querySelectorAll('[data-region]')].filter(shown)
    .map((el) => el.dataset.region);
  const steps = [...document.querySelectorAll('[data-form-step]')].map((step) =>
    [...step.querySelectorAll('input, select, textarea')].filter((c) =>
      !['hidden', 'submit', 'button'].includes(c.type) && shown(c)).length);
  const wide = [...document.querySelectorAll('body *')].filter((el) =>
    shown(el) && el.getBoundingClientRect().right > width + 1)
    .slice(0, 5).map((el) => el.tagName.toLowerCase() + '.' + el.className);
  const cell = document.querySelector('tbody td:not([colspan])');
  const heading = document.querySelector('h1');
  return {
    width,
    scroll: document.documentElement.scrollWidth,
    bodyScroll: document.body.scrollWidth,
    regions, steps, wide,
    bar: document.querySelectorAll('nav[aria-label="Main"] > ul > li').length,
    cellDisplay: cell ? getComputedStyle(cell).display : null,
    headingShown: !!heading && shown(heading),
  };
}
"""


def _launch(playwright: Any) -> Any:
    try:
        return playwright.chromium.launch()
    except Exception as error:
        if "Executable doesn't exist" in str(error) or "playwright install" in str(error):
            pytest.fail(INSTALL_HINT, pytrace=False)
        raise


def browser_problems(
    page: Any, label: str, width: int, regions: tuple[str, ...] | None
) -> list[str]:
    """What is wrong with the page now loaded in ``page`` at ``width`` pixels, as sentences."""
    found = page.evaluate(MEASURE)
    problems: list[str] = []
    if found["scroll"] > width or found["bodyScroll"] > width:
        problems.append(f"{label}: horizontal scroll {found['scroll']}px")
    if found["wide"]:
        problems.append(f"{label}: content past the right edge {found['wide']}")
    if len(found["regions"]) > 4 or len(set(found["regions"])) != len(found["regions"]):
        problems.append(f"{label}: regions as rendered {found['regions']}")
    if regions is not None and tuple(found["regions"]) != regions:
        problems.append(f"{label}: {found['regions']} but registry says {regions}")
    if any(count > 4 for count in found["steps"]):
        problems.append(f"{label}: fields per step as rendered {found['steps']}")
    if found["bar"] > 4:
        problems.append(f"{label}: the global bar shows {found['bar']} items; four at most")
    if not found["headingShown"]:
        problems.append(f"{label}: no visible heading")
    expected = "block" if width <= PHONE_TABLE_BREAKPOINT else "table-cell"
    if found["cellDisplay"] not in (None, expected):
        problems.append(f"{label}: table cells are {found['cellDisplay']}, expected {expected}")
    return problems


def _collect_pages(
    owner: Client,
    item: Item,
    nurse: User,
    grant: CapabilityGrant,
    reader: Client,
) -> dict[str, tuple[str, tuple[str, ...] | None]]:
    """path-with-query -> (html, regions the registry declares or None when unregistered)."""
    pages: dict[str, tuple[str, tuple[str, ...] | None]] = {}
    owner.post(
        "/stock/items/new/",
        {"sku": "SYN-NEW", "display_name": "SYN New", "strength_text": "1 mg", "dosage_form": "x"},
    )
    for key, address in s01_pages(item, nurse, grant).items():
        response = owner.get(address)
        assert response.status_code == 200, address
        pages[address] = (response.content.decode(), BY_KEY[key].regions)
    response = owner.get("/covers/")
    pages["/covers/"] = (response.content.decode(), BY_KEY["covers"].regions)
    pages["/login/"] = (Client().get("/login/").content.decode(), BY_KEY["sign_in"].regions)
    forbidden = reader.get("/people/")
    assert forbidden.status_code == 403
    pages["/__forbidden__/"] = (forbidden.content.decode(), BY_KEY["error"].regions)
    return pages


def test_every_screen_fits_phone_and_laptop_width_in_a_real_browser(
    world: dict[str, object],  # noqa: F811
    person: Callable[[str, list[str]], Client],
    password: str,
) -> None:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:  # pragma: no cover - the dependency is locked in the dev group
        pytest.fail("The playwright package is missing: run uv sync --locked.", pytrace=False)

    owner: Client = world["client"]  # type: ignore[assignment]
    reader = person("syn-reader", [])
    pages = _collect_pages(
        owner,
        world["item"],  # type: ignore[arg-type]
        world["nurse"],  # type: ignore[arg-type]
        world["grant"],  # type: ignore[arg-type]
        reader,
    )
    # 20 pages measured: the 17 S01 screens of ``s01_pages``, "Your cover", the sign-in page and
    # the forbidden page. The bound was 80 (89 measured) while 69 prototype pages were counted;
    # the prototype loop is retired and the real screens of S03 to S08 are checked by
    # purchasing/tests/test_browser_layout.py, finance/tests/test_money_screens.py,
    # issuing/tests/test_browser_layout.py, finance/tests/test_supplier_browser_layout.py and
    # reconciliation/tests/test_browser_layout.py and people/tests/test_pay_browser_layout.py.
    assert len(pages) == 20
    stylesheet = CSS.read_bytes()
    problems: list[str] = []
    served = 0

    def serve(route: Any) -> None:
        nonlocal served
        url = route.request.url
        path = url.removeprefix(HOST)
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
    assert served >= len(pages) * len(WIDTHS), "every page was loaded in the browser"
    assert not problems, f"{len(problems)} problems, first 25:\n" + "\n".join(problems[:25])


def test_the_browser_check_catches_what_it_claims_to(monkeypatch: pytest.MonkeyPatch) -> None:
    """The measurements fail on fabricated pages: overflow, a fifth region, a fifth field in a
    step, tables that do not stack, no heading, a fifth global-bar item. (No database involved.)"""
    from playwright.sync_api import sync_playwright

    section = '<section data-region="R{n}" aria-label="x">text</section>'
    five_regions = "".join(section.format(n=n) for n in (1, 2, 3, 4, 1))
    fields = "".join(f'<input id="f{n}" aria-label="f">' for n in range(5))
    table = "<table><tbody><tr><td>cell</td></tr></tbody></table>"
    html = {
        "/ok/": f"<h1>ok</h1>{section.format(n=1)}<div data-form-step>{fields[:100]}</div>",
        "/wide/": '<h1>wide</h1><div style="width:3000px">wide</div>',
        "/regions/": f"<h1>r</h1>{five_regions}",
        "/fields/": f"<h1>f</h1><div data-form-step>{fields}</div>",
        "/table/": f"<h1>t</h1>{table}",
        "/noheading/": "<p>no heading</p>",
        "/bar/": '<h1>b</h1><nav aria-label="Main"><ul>' + "<li>x</li>" * 5 + "</ul></nav>",
    }

    def serve(route: Any) -> None:
        path = route.request.url.removeprefix(HOST)
        body = html.get(path)
        route.fulfill(status=200 if body else 404, content_type="text/html", body=body or "")

    with sync_playwright() as playwright:
        browser = _launch(playwright)
        try:
            page = browser.new_context(viewport={"width": 375, "height": 800}).new_page()
            page.route("**/*", serve)
            found = {}
            for path in html:
                page.goto(HOST + path)
                found[path] = " ".join(browser_problems(page, path, 375, None))
        finally:
            browser.close()
    assert found["/ok/"] == "", found["/ok/"]
    assert "horizontal scroll" in found["/wide/"]
    assert "regions as rendered" in found["/regions/"]
    assert "fields per step" in found["/fields/"]
    assert "table cells are table-cell, expected block" in found["/table/"], "no CSS: no stacking"
    assert "no visible heading" in found["/noheading/"]
    assert "global bar shows 5 items" in found["/bar/"]


def test_a_missing_browser_fails_with_the_install_command_and_never_skips() -> None:
    class Missing:
        class chromium:
            @staticmethod
            def launch() -> None:
                raise RuntimeError(
                    "BrowserType.launch: Executable doesn't exist at the browser path"
                )

    with pytest.raises(pytest.fail.Exception, match="playwright install chromium"):
        _launch(Missing)
