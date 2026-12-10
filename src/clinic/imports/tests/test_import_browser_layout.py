"""Every S10 screen at 375 and 1280 pixels in headless Chromium (T19 through the layout test),
with the UI track's measurements: no horizontal scroll or content past the edge, the registered
regions only, at most four fields per step, a visible heading, stacked table cells on a phone.

Same limits as the UI track's check: one engine, two widths, page loads only, pages served from
Django's rendered HTML by request interception; layout evidence, not usability evidence. No key
was pressed: keyboard reach is the static audit of the served HTML (real controls, labels, skip
link first). Without the Chromium browser the test fails with the install instruction and is
never skipped.
"""

from __future__ import annotations

from typing import Any

import pytest

from clinic.finance.tests.test_money_screens import signed_in
from clinic.identity.testing import Clock
from clinic.imports.models import StagedRow
from clinic.imports.testing import STOCK_COLUMNS, ImportWorld, cash_row, stock_row
from clinic.ui.screens import BY_KEY
from clinic.ui.tests.test_browser_layout import CSS, HOST, WIDTHS, _launch, browser_problems

pytestmark = pytest.mark.django_db


def test_every_s10_screen_fits_phone_and_laptop_width_in_a_real_browser(
    import_world: ImportWorld, password: str, frozen_clock: Clock
) -> None:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:  # pragma: no cover - the dependency is locked in the dev group
        pytest.fail("The playwright package is missing: run uv sync --locked.", pytrace=False)

    w = import_world
    preparer = signed_in(w.preparer, password, frozen_clock)
    reviewer = signed_in(w.reviewer, password, frozen_clock)
    # A posted stock batch with a sheet, a submitted cash batch, an unresolved name-matched row.
    posted = w.run(
        "stock",
        [
            stock_row("SYN-R1", "2", code=w.tablets.sku, unit="strip", cost="12.50"),
            stock_row("SYN-R2", "5", code=w.amoxil_250.sku, lot="", expiry="", place="HOLD"),
        ],
        {
            "rows": 2,
            "value_minor": 2500,
            "unknown_cost_rows": 1,
            "quantities": {w.tablets.sku: "20", w.amoxil_250.sku: "5"},
        },
    )
    pending = w.stage("cash", [cash_row("SYN-C1", w.till.account.code, "1,250.00")])
    w.validate(pending)
    w.submit(pending)
    by_name = w.mapping(
        "stock",
        columns={k: v for k, v in STOCK_COLUMNS.items() if k != "item_sku"},
        code="SYN-NAMED",
    )
    open_batch = w.stage(
        "stock",
        [
            stock_row("SYN-N1", "5", name=w.amoxil_250.display_name),
            stock_row("SYN-N2", "x", name=w.amoxil_500.display_name),
        ],
        chosen=by_name,
    )
    w.validate(open_batch)
    assert StagedRow.objects.filter(batch_id=open_batch.pk, state="unresolved").exists()
    pages: dict[str, tuple[str, tuple[str, ...]]] = {}

    def load(client: Any, address: str, key: str, label: str = "") -> None:
        response = client.get(address)
        assert response.status_code == 200, (address, response.status_code)
        pages[label or address] = (response.content.decode(), BY_KEY[key].regions)

    load(preparer, "/settings/import/", "imports")
    load(preparer, "/settings/import/mappings/new/", "import_mapping")
    load(preparer, f"/settings/import/{open_batch.pk}/", "import_batch")
    load(preparer, f"/settings/import/{open_batch.pk}/rows/1/", "import_row")
    load(preparer, f"/settings/import/{open_batch.pk}/rows/2/", "import_row")
    load(preparer, f"/settings/import/{open_batch.pk}/abandon/", "import_abandon")
    load(reviewer, f"/settings/import/{pending.pk}/", "import_batch")
    load(reviewer, f"/settings/import/{pending.pk}/approve/", "import_approve")
    load(reviewer, f"/settings/import/{posted.pk}/", "import_batch")
    load(reviewer, f"/settings/import/{posted.pk}/sheet/", "import_sheet")
    load(reviewer, "/settings/import/source-ledger/", "import_ledger")
    load(reviewer, "/settings/import/cutover/", "import_cutover")
    refused = reviewer.post(f"/settings/import/{pending.pk}/approve/", {"rows": "x"})
    assert refused.status_code == 200
    pages["/__error__/approve/"] = (refused.content.decode(), BY_KEY["import_approve"].regions)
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
    assert not problems, "\n".join(problems[:25])
