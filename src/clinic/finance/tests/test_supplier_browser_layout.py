"""Every S06 screen at 375 and 1280 pixels in headless Chromium (USER-19 dependency), with the UI
track's measurements: no horizontal scroll or content past the edge, the registered regions only,
at most four fields per step, a visible heading, stacked table cells on a phone.

Same limits as the UI track's check: one engine, two widths, page loads only, pages served from
Django's rendered HTML by request interception; layout evidence, not usability evidence. The
Chromium browser is installed once per machine (docs/application/development-guide.md); without
it the test fails with that instruction and is never skipped.
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import Any
from urllib.parse import urlencode

import pytest

from clinic.finance import suppliers
from clinic.finance.supplier_testing import SupplierWorld
from clinic.finance.tests.test_supplier_screens import (  # noqa: F401 (fixtures)
    Crew,
    crew,
    posted_invoice,
    world,
)
from clinic.operations.testing import lcu
from clinic.purchasing import returns
from clinic.ui.screens import BY_KEY
from clinic.ui.tests.test_browser_layout import CSS, HOST, WIDTHS, _launch, browser_problems

pytestmark = pytest.mark.django_db


def test_every_s06_screen_fits_phone_and_laptop_width_in_a_real_browser(
    world: SupplierWorld,  # noqa: F811
    crew: Crew,  # noqa: F811
) -> None:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:  # pragma: no cover - the dependency is locked in the dev group
        pytest.fail("The playwright package is missing: run uv sync --locked.", pytrace=False)

    obligation = posted_invoice(world, reference="SYN-INV-L1")
    assert obligation is not None
    receipt = world.receive("10", lot="SYN-LOT-L")
    layer = suppliers.receipt_layer(receipt)
    assert layer is not None
    returns.dispatch_return(
        world.ctx(world.keeper), key=uuid.uuid4(), supplier_id=world.supplier.pk,
        dispatch_date=date(2026, 11, 3), reference="SYN-RN-L", reason="expired",
        lines=[returns.ReturnLineInput(layer.pk, "3", "SYN supplier agreed by phone")],
    )  # fmt: skip
    draft = suppliers.start_invoice(
        world.authority(), supplier=world.supplier, reference="SYN-INV-L2",
        invoice_date=date(2026, 11, 3), stated_total=lcu(13_000),
    )  # fmt: skip
    line = world.receive("10", lot="SYN-LOT-M")
    suppliers.add_line(world.authority(), draft.pk, draft.version, amount=lcu(12_000),
                       receipt_line_id=line.pk, quantity="10")  # fmt: skip
    draft.refresh_from_db()
    suppliers.add_line(world.authority(), draft.pk, draft.version, amount=lcu(1_000),
                       description="SYN delivery fee")  # fmt: skip
    empty = suppliers.start_invoice(
        world.authority(), supplier=world.supplier, reference="SYN-INV-L3",
        invoice_date=date(2026, 11, 3), stated_total=lcu(500),
    )  # fmt: skip
    world.fund(100_000)
    sid = world.supplier.pk
    start = {"supplier": str(sid), "cash_account": str(world.cash.till.pk), "amount": "100.00",
             "paid_date": ""}  # fmt: skip
    query = urlencode(start)
    pages: dict[str, tuple[str, tuple[str, ...]]] = {}

    def load(client: Any, address: str, key: str, label: str = "") -> None:
        response = client.get(address)
        assert response.status_code == 200, (address, response.status_code)
        pages[label or address] = (response.content.decode(), BY_KEY[key].regions)

    load(crew.clerk, f"/suppliers/{sid}/invoice/", "supplier_invoice_identity")
    load(crew.clerk, f"/suppliers/invoices/{draft.pk}/", "supplier_invoice_matching")
    load(crew.reviewer, f"/suppliers/invoices/{draft.pk}/", "supplier_invoice_matching",
         f"/suppliers/invoices/{draft.pk}/?as=reviewer")  # fmt: skip
    load(crew.clerk, f"/suppliers/invoices/{empty.pk}/", "supplier_invoice_matching")
    credit = {"reference": "SYN-CN-L", "credit_date": "2026-11-03", "amount": "10.00",
              "basis": "return"}  # fmt: skip
    credit_2 = urlencode({**credit, "step": 2})
    credit_3 = urlencode({**credit, "evidence": "SYN note", "step": 3})
    load(crew.clerk, f"/suppliers/{sid}/credit/", "supplier_credit")
    load(crew.clerk, f"/suppliers/{sid}/credit/?{credit_2}", "supplier_credit")
    load(crew.clerk, f"/suppliers/{sid}/credit/?{credit_3}", "supplier_credit")
    load(crew.clerk, "/money/pay/", "pay_supplier")
    load(crew.clerk, f"/money/pay/allocate/?{query}", "pay_allocations")
    load(crew.clerk, f"/money/pay/allocate/?{query}&step=3", "pay_allocations")
    load(crew.keeper, "/stock/returns/", "returns")
    load(crew.keeper, f"/stock/returns/?supplier={sid}", "returns")
    load(crew.keeper, "/stock/returns/dispatch/", "return_dispatch")
    load(crew.keeper, f"/stock/returns/dispatch/?supplier={sid}", "return_dispatch")
    note = urlencode({"supplier": sid, "reference": "SYN-RN-L2", "reason": "expired",
                      "dispatch_date": "2026-11-03", "step": 2})  # fmt: skip
    load(crew.keeper, f"/stock/returns/dispatch/?{note}", "return_dispatch")
    load(crew.poster, "/settings/return-policy/", "return_policy")
    load(crew.poster, f"/settings/return-policy/?supplier={sid}", "return_policy")
    policy = urlencode({"supplier": sid, "status": "confirmed", "effective_from": "2026-01-01",
                        "step": 2})  # fmt: skip
    load(crew.poster, f"/settings/return-policy/?{policy}", "return_policy")
    load(crew.clerk, f"/suppliers/{sid}/", "supplier")
    # Pages with errors on the form.
    refused = crew.clerk.post("/money/pay/allocate/", {**start, "alloc1_amount": "5.00",
                                                       "key": str(uuid.uuid4())})  # fmt: skip
    assert refused.status_code == 200
    pages["/__error__/pay/"] = (refused.content.decode(), BY_KEY["pay_allocations"].regions)
    refused = crew.clerk.post(f"/suppliers/{sid}/credit/", {"reference": ""})
    assert refused.status_code == 200
    pages["/__error__/credit/"] = (refused.content.decode(), BY_KEY["supplier_credit"].regions)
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
