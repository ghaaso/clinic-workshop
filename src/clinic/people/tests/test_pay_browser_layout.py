"""Every S08 screen at 375 and 1280 pixels in headless Chromium (T19 through the layout test),
with the UI track's measurements: no horizontal scroll or content past the edge, the registered
regions only, at most four fields per step, a visible heading, stacked table cells on a phone.

Same limits as the UI track's check: one engine, two widths, page loads only, pages served from
Django's rendered HTML by request interception; layout evidence, not usability evidence. Without
the Chromium browser the test fails with the install instruction and is never skipped.
"""

from __future__ import annotations

from typing import Any

import pytest

from clinic.operations.testing import lcu
from clinic.people import accruals
from clinic.people.testing import PayWorld, accrue, correct, draft_accrual, pay
from clinic.people.tests.test_pay_screens import Crew, crew  # noqa: F401 (fixture)
from clinic.ui.screens import BY_KEY
from clinic.ui.tests.test_browser_layout import CSS, HOST, WIDTHS, _launch, browser_problems

pytestmark = pytest.mark.django_db


def test_every_s08_screen_fits_phone_and_laptop_width_in_a_real_browser(
    pay_world: PayWorld,
    crew: Crew,  # noqa: F811
) -> None:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:  # pragma: no cover - the dependency is locked in the dev group
        pytest.fail("The playwright package is missing: run uv sync --locked.", pytrace=False)

    pay_world.fund(100_000)
    posted = accrue(pay_world, 28_000, components=(("addition", 2_000),))
    pay(pay_world, posted, 20_000)
    correct(pay_world, posted, 29_000)
    pending = accruals.start_correction(
        pay_world.authority(pay_world.maker),
        accrual_id=posted.pk,
        base=lcu(31_000),
        reason="SYN agreed raise",
    )
    draft = draft_accrual(
        pay_world, 25_000, period=pay_world.november, components=(("reduction", 500),)
    )
    pages: dict[str, tuple[str, tuple[str, ...]]] = {}

    def load(client: Any, address: str, key: str, label: str = "") -> None:
        response = client.get(address)
        assert response.status_code == 200, (address, response.status_code)
        pages[label or address] = (response.content.decode(), BY_KEY[key].regions)

    load(crew.reader, "/pay/", "pay")
    load(crew.approver, "/pay/approvals/", "pay_approval")
    load(crew.approver, f"/pay/approvals/?accrual={draft.pk}", "pay_approval")
    load(crew.maker, "/pay/staff/", "pay_staff")
    load(crew.maker, "/pay/accruals/new/", "pay_accrual_new")
    load(crew.maker, f"/pay/accruals/{draft.pk}/", "pay_accrual")
    load(crew.maker, f"/pay/accruals/{posted.pk}/", "pay_accrual")
    load(crew.reader, f"/pay/accruals/{posted.pk}/", "pay_accrual", f"/pay/accruals/{posted.pk}/r")
    # Gate G08-20: the payer's views (payments listed) and a correction awaiting approval.
    load(crew.payer, "/pay/", "pay", "/pay/?as=payer")
    load(crew.payer, f"/pay/accruals/{posted.pk}/", "pay_accrual", f"/pay/accruals/{posted.pk}/p")
    load(crew.approver, f"/pay/approvals/?accrual={pending.pk}", "pay_approval")
    load(crew.payer, "/pay/payments/new/", "pay_payment_new")
    load(crew.payer, f"/pay/payments/new/?accrual={posted.pk}", "pay_payment_new")
    refused = crew.maker.post("/pay/accruals/new/", {"source_reference": ""})
    assert refused.status_code == 200
    pages["/__error__/accrual/"] = (refused.content.decode(), BY_KEY["pay_accrual_new"].regions)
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
