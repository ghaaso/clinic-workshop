"""S09 drill-down links: a row opens the record it comes from, only where the viewer may open it.

A click that ends in a refusal is a defect, so a link to a screen the viewer cannot open is
dropped from the report (HTML and JSON alike), and a document History would not show is not
linked.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

import pytest
from django.test import Client

from clinic.finance.supplier_testing import SupplierWorld
from clinic.operations.testing import StockWorld
from clinic.reporting.testing import day, receive
from clinic.reporting.tests.test_review_purchasing_metrics import saved_not_verified

pytestmark = pytest.mark.django_db


def table_links(html: str) -> list[str]:
    table = html.split("<tbody>", 1)[1].split("</tbody>", 1)[0] if "<tbody>" in html else ""
    return re.findall(r'<td data-label="[^"]*"[^>]*><a href="([^"]+)"', table)


def test_history_links_follow_what_history_would_show_the_viewer(
    stock_world: StockWorld, client_for: Callable[..., Client], frozen_clock: Any
) -> None:
    world = stock_world
    receive(world, "100", at=day(11, 2))
    frozen_clock.current = day(11, 4)
    query = {"view": "transactions", "item": str(world.item.pk)}
    with_history = client_for("report.stock", "audit.read").get("/reports/on-hand/", query)
    links = table_links(with_history.content.decode())
    assert len(links) == 1 and links[0].startswith("/history/")
    without = client_for("report.stock").get("/reports/on-hand/", query)
    assert table_links(without.content.decode()) == []
    as_json = client_for("report.stock").get("/reports/on-hand/", {**query, "format": "json"})
    assert all("link" not in row for row in as_json.json()["rows"])  # absent, not empty


def test_a_link_to_a_screen_the_viewer_cannot_open_is_dropped(
    supplier_world: SupplierWorld, client_for: Callable[..., Client], frozen_clock: Any
) -> None:
    saved_not_verified(supplier_world)
    frozen_clock.current = day(11, 5)
    reader = client_for("report.stock")
    html = reader.get("/reports/awaiting-verification/").content.decode()
    assert "SYN-DN-WAIT" not in html or table_links(html) == []
    assert table_links(html) == []
    verifier = client_for("report.stock", "receipt.verify")
    assert table_links(verifier.get("/reports/awaiting-verification/").content.decode()) == [
        "/purchases/awaiting-verification/"
    ]
    # the related link of the on-hand report to the same screen follows the same rule
    on_hand = reader.get("/reports/on-hand/").content.decode()
    assert "/purchases/awaiting-verification/" not in on_hand
    on_hand = verifier.get("/reports/on-hand/").content.decode()
    assert "/purchases/awaiting-verification/" in on_hand
