"""Every S03 screen at 375 and 1280 pixels in headless Chromium (USER-19 dependency), with the
UI track's measurements: no horizontal scroll or content past the edge, the registered regions
only, at most four fields per step, a visible heading, stacked table cells on a phone.

Same limits as the UI track's check: one engine, two widths, page loads only, pages served from
Django's rendered HTML by request interception; layout evidence, not usability evidence.
"""

from __future__ import annotations

from typing import Any

import pytest
from django.test import Client

from clinic.catalogue.models import Item
from clinic.identity.testing import Clock
from clinic.inventory.models import Location
from clinic.purchasing import orders
from clinic.purchasing.testing import LineSpec, Staff, place_order, saved_check
from clinic.purchasing.tests.test_screens import client_for
from clinic.ui.screens import BY_KEY
from clinic.ui.tests.test_browser_layout import CSS, HOST, WIDTHS, _launch, browser_problems

pytestmark = pytest.mark.django_db


def test_every_purchasing_screen_fits_phone_and_laptop_width_in_a_real_browser(
    staff: Staff, password: str, frozen_clock: Clock, paracetamol: Item, pharmacy: Location,
) -> None:  # fmt: skip
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:  # pragma: no cover - the dependency is locked in the dev group
        pytest.fail("The playwright package is missing: run uv sync --locked.", pytrace=False)

    lead = staff("syn-lead", "purchase.request", "order.line.update", "supplier.read",
                 "stock.read", "receipt.create", "receipt.verify")  # fmt: skip
    doctor = staff("syn-doctor", "purchase.approve")
    receiver = staff("syn-receiver", "receipt.create")
    supplier = orders.create_supplier(lead, name="SYN Supplier A")
    ordered = place_order(lead, doctor, supplier, [(paracetamol, "200")])
    order_line = ordered.lines.get()
    draft = orders.create_order(lead, supplier=supplier)
    spec = LineSpec(pack="strip", offered="12", accepted="10", rejected="2",
                    reason="damaged_on_arrival", custody="returned_with_delivery")  # fmt: skip
    mine = saved_check(lead, supplier, [(paracetamol, spec)], reference="SYN-DN-1")
    line = mine.lines.get()
    theirs = saved_check(receiver, supplier, [(paracetamol, spec)], reference="SYN-DN-2")
    client: Client = client_for(lead, password, frozen_clock)
    addresses = {
        "/purchases/": "purchases",
        "/stock/reorder/": "reorder",
        "/suppliers/new/": "supplier_new",
        f"/suppliers/{supplier.pk}/": "supplier",
        f"/suppliers/{supplier.pk}/schedule/": "supplier_schedule",
        "/purchases/request/": "purchase_request_new",
        f"/purchases/requests/{draft.pk}/": "purchase_request",
        f"/purchases/requests/{ordered.pk}/": "purchase_request",
        f"/purchases/requests/{draft.pk}/approval/": "purchase_request_step",
        "/purchases/receive/": "receive_delivery",
        f"/purchases/receive/{mine.pk}/2/": "receive_lines",
        f"/purchases/receive/{mine.pk}/2/{line.pk}/": "receive_quantities",
        f"/purchases/receive/{mine.pk}/3/{line.pk}/": "receive_batch",
        f"/purchases/receive/{mine.pk}/4/": "receive_finish",
        "/purchases/awaiting-verification/": "awaiting_verification",
        f"/purchases/awaiting-verification/{theirs.pk}/": "verify_receipt",
        f"/purchases/awaiting-verification/{mine.pk}/": "verify_receipt",
        "/purchases/not-supplied/": "lines_not_supplied",
        f"/purchases/not-supplied/{order_line.pk}/": "line_disposition",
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
