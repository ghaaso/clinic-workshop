"""GP-06: no link leads where the person cannot go. The supplier page needs ``supplier.read``;
a viewer without it sees supplier names as text on the Purchases list, Lines not supplied and the
usual-days page, and a viewer with it sees the links."""

from __future__ import annotations

from decimal import Decimal

import pytest

from clinic.catalogue.models import Item
from clinic.identity.permissions import Authority
from clinic.identity.testing import Clock
from clinic.purchasing.models import Supplier
from clinic.purchasing.testing import Staff, place_order
from clinic.purchasing.tests.test_screens import client_for

pytestmark = pytest.mark.django_db


def test_purchases_list_links_the_supplier_only_to_a_reader(
    staff: Staff, password: str, frozen_clock: Clock, supplier: Supplier
) -> None:
    reader = client_for(staff("syn-reader", "purchase.request", "supplier.read"), password,
                        frozen_clock)  # fmt: skip
    plain = client_for(staff("syn-plain", "purchase.request"), password, frozen_clock)
    href = f'href="/suppliers/{supplier.pk}/"'
    assert href in reader.get("/purchases/").content.decode()
    html = plain.get("/purchases/").content.decode()
    assert f"Supplier: {supplier.name}" in html
    assert f"/suppliers/{supplier.pk}/" not in html


def test_usual_days_page_links_back_only_for_a_reader(
    staff: Staff, password: str, frozen_clock: Clock, supplier: Supplier
) -> None:
    url = f"/suppliers/{supplier.pk}/schedule/"
    reader = client_for(staff("syn-reader", "purchase.request", "supplier.read"), password,
                        frozen_clock)  # fmt: skip
    plain = client_for(staff("syn-plain", "purchase.request"), password, frozen_clock)
    html = reader.get(url).content.decode()
    assert f'href="/suppliers/{supplier.pk}/"' in html  # crumb and Cancel
    html = plain.get(url).content.decode()
    assert supplier.name in html
    assert f'href="/suppliers/{supplier.pk}/"' not in html
    assert 'href="/purchases/"' in html  # Cancel falls back to Purchases


def test_saving_usual_days_returns_a_viewer_without_the_supplier_page_to_purchases(
    staff: Staff, password: str, frozen_clock: Clock, supplier: Supplier
) -> None:
    plain = client_for(staff("syn-plain", "purchase.request"), password, frozen_clock)
    response = plain.post(f"/suppliers/{supplier.pk}/schedule/", {
        "version": str(supplier.version), "usual_order_days": "SYN Fridays",
        "usual_delivery_days": "", "order_channel": ""})  # fmt: skip
    assert response.status_code == 302 and response["Location"] == "/purchases/"


def test_lines_not_supplied_links_the_supplier_only_to_a_reader(
    staff: Staff, password: str, frozen_clock: Clock, supplier: Supplier, paracetamol: Item,
    requester: Authority, doctor: Authority,
) -> None:  # fmt: skip
    place_order(requester, doctor, supplier, [(paracetamol, Decimal("10"))])
    reader = client_for(staff("syn-reader", "order.line.update", "supplier.read"), password,
                        frozen_clock)  # fmt: skip
    plain = client_for(staff("syn-plain", "order.line.update"), password, frozen_clock)
    href = f'href="/suppliers/{supplier.pk}/"'
    assert href in reader.get("/purchases/not-supplied/").content.decode()
    html = plain.get("/purchases/not-supplied/").content.decode()
    assert f"Supplier: {supplier.name}" in html
    assert f"/suppliers/{supplier.pk}/" not in html
