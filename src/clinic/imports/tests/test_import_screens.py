"""S10 screens: UI-68 and its pages in the four-region budget, the whole flow through the
browser forms (stage, validate, decide, submit, approve, post, sheet, ledger, cutover), and
every S10 address refusing anonymous and unauthorized callers.

All files are synthetic (``SYN`` labels); expected texts are written out by hand.
"""

from __future__ import annotations

import io
import re
import uuid

import pytest
from django.test import Client

from clinic.finance.tests.test_money_screens import signed_in
from clinic.identity.testing import Clock
from clinic.imports.models import Cutover, StagedBatch
from clinic.imports.testing import (
    CUTOFF,
    ImportWorld,
    csv_bytes,
    make_person,
    pay_row,
    stock_row,
)
from clinic.inventory.models import StockMovement
from clinic.ui.screens import BY_KEY
from clinic.ui.tests.test_screens import check_page

pytestmark = pytest.mark.django_db


def page(client: Client, address: str, screen: str) -> str:
    response = client.get(address)
    assert response.status_code == 200, (address, response.status_code)
    html = response.content.decode()
    check_page(html, BY_KEY[screen].regions)
    return html


def hidden(html: str, name: str) -> str:
    found = re.search(rf'name="{name}" value="([^"]+)"', html)
    assert found, name
    return found.group(1)


def upload(rows: list[dict[str, str]], name: str = "SYN-stock.csv") -> io.BytesIO:
    handle = io.BytesIO(csv_bytes(rows))
    handle.name = name
    return handle


def test_the_whole_flow_through_the_screens(
    import_world: ImportWorld, password: str, frozen_clock: Clock
) -> None:
    w = import_world
    preparer = signed_in(w.preparer, password, frozen_clock)
    reviewer = signed_in(w.reviewer, password, frozen_clock)
    chosen = w.mapping("stock")
    name = w.amoxil_250.display_name
    rows = [
        stock_row("SYN-R1", "2", code=w.tablets.sku, unit="strip", cost="12.50"),
        stock_row("SYN-R2", "x", code=w.amoxil_500.sku),
    ]
    html = page(preparer, "/settings/import/", "imports")
    assert "SYN-STOCK-SHEET v1" in html and "until the clinic confirms" in html
    response = preparer.post(
        "/settings/import/",
        {
            "mapping": str(chosen.pk),
            "file": upload(rows),
            "cutoff_date": CUTOFF.isoformat(),
        },
    )
    assert response.status_code == 302
    batch = StagedBatch.objects.get()
    address = f"/settings/import/{batch.pk}/"
    assert response["Location"] == address
    html = page(preparer, address, "import_batch")
    assert (
        preparer.post(
            address, {"action": "validate", "version": hidden(html, "version")}
        ).status_code
        == 302
    )
    html = page(preparer, address, "import_batch")
    assert "rejected or unresolved" in html
    # Exclude the rejected row consciously.
    row_html = page(preparer, f"{address}rows/2/", "import_row")
    assert "Qty" in row_html
    preparer.post(
        f"{address}rows/2/",
        {
            "version": hidden(row_html, "version"),
            "choice": "",
            "exclude_reason": "SYN illegible; recount",
        },
    )
    html = page(preparer, address, "import_batch")
    preparer.post(address, {"action": "submit", "version": hidden(html, "version")})
    batch.refresh_from_db()
    assert batch.stage == "submitted"
    # The preparer cannot approve: the page says why.
    html = page(preparer, address, "import_batch")
    assert "a second person approves" in html
    # The reviewer sees no dry-run figure before entering the control sheet's (P3).
    assert "Dry run hidden" in page(reviewer, address, "import_batch")
    approve_html = page(reviewer, f"{address}approve/", "import_approve")
    assert "Rows that would post" not in approve_html
    wrong = reviewer.post(
        f"{address}approve/",
        {
            "version": hidden(approve_html, "version"),
            "key": hidden(approve_html, "key"),
            "rows": "1",
            "totals": f"{w.tablets.sku} = 21",
            "note": "",
        },
    )
    assert wrong.status_code == 200 and "disagree" in wrong.content.decode()
    reviewer.post(
        f"{address}approve/",
        {
            "version": hidden(approve_html, "version"),
            "key": str(uuid.uuid4()),
            "rows": "1",
            "totals": f"{w.tablets.sku} = 20\nvalue = 25.00",
            "note": "SYN checked",
        },
    )
    batch.refresh_from_db()
    assert batch.stage == "approved"
    html = page(reviewer, address, "import_batch")
    reviewer.post(
        address, {"action": "post", "version": hidden(html, "version"), "key": hidden(html, "key")}
    )
    batch.refresh_from_db()
    assert batch.status == "posted"
    assert StockMovement.objects.filter(item=w.tablets).count() == 1
    sheet = page(reviewer, f"{address}sheet/", "import_sheet")
    assert "equals the signed control sheet" in sheet and "never a plug" in sheet
    ledger = page(reviewer, "/settings/import/source-ledger/", "import_ledger")
    assert "SYN-STOCK-SHEET:SYN-R1" in ledger
    cut = page(reviewer, "/settings/import/cutover/", "import_cutover")
    reviewer.post(
        "/settings/import/cutover/",
        {
            "key": hidden(cut, "key"),
            "group": "stock",
            "cutover_date": CUTOFF.isoformat(),
            "superseded_sources": "SYN stock register",
        },
    )
    assert Cutover.objects.filter(group="stock").exists()
    assert name  # the duplicate-name items exist in the world but are not used here


def test_abandon_page(import_world: ImportWorld, password: str, frozen_clock: Clock) -> None:
    w = import_world
    preparer = signed_in(w.preparer, password, frozen_clock)
    batch = w.stage("stock", [stock_row("SYN-R1", "20", code=w.tablets.sku)])
    address = f"/settings/import/{batch.pk}/abandon/"
    assert "Abandon this batch" in page(preparer, f"/settings/import/{batch.pk}/", "import_batch")
    html = page(preparer, address, "import_abandon")
    response = preparer.post(address, {"version": hidden(html, "version"),
                                       "reason": "SYN recount needed"})  # fmt: skip
    assert response.status_code == 302
    batch.refresh_from_db()
    assert (batch.status, batch.abandon_reason) == ("abandoned", "SYN recount needed")


def test_new_mapping_page(import_world: ImportWorld, password: str, frozen_clock: Clock) -> None:
    w = import_world
    preparer = signed_in(w.preparer, password, frozen_clock)
    page(preparer, "/settings/import/mappings/new/", "import_mapping")
    response = preparer.post(
        "/settings/import/mappings/new/",
        {
            "source_code": "SYN-CASH-BOOK",
            "target": "cash",
            "date_format": "DD/MM/YYYY",
            "columns": "source_id = Ref\naccount = Acct\namount = Balance\nevidence = Counted",
        },
    )
    assert response.status_code == 302
    refused = preparer.post(
        "/settings/import/mappings/new/",
        {
            "source_code": "REAL-REGISTER",
            "target": "cash",
            "date_format": "DD/MM/YYYY",
            "columns": "account = Acct",
        },
    )
    assert refused.status_code == 200 and "SYN-" in refused.content.decode()


ADDRESSES = (
    "/settings/import/",
    "/settings/import/mappings/new/",
    "/settings/import/source-ledger/",
    "/settings/import/cutover/",
    "/settings/import/{batch}/",
    "/settings/import/{batch}/rows/1/",
    "/settings/import/{batch}/approve/",
    "/settings/import/{batch}/sheet/",
    "/settings/import/{batch}/abandon/",
)


def test_every_s10_address_refuses_anonymous_and_unauthorized_callers(
    import_world: ImportWorld, password: str, frozen_clock: Clock
) -> None:
    w = import_world
    batch = w.run(
        "stock",
        [stock_row("SYN-R1", "20", code=w.tablets.sku)],
        {"rows": 1, "unknown_cost_rows": 1, "quantities": {w.tablets.sku: "20"}},
    )
    pay = w.stage("pay", [pay_row("SYN-P1", w.employee.staff_code, "300.00")])
    anonymous = Client()
    stranger = signed_in(
        make_person("syn-stranger-s10", ["stock.read"], w.at), password, frozen_clock
    )
    config_only = signed_in(
        make_person("syn-config-s10", ["clinic.configure"], w.at), password, frozen_clock
    )
    for template in ADDRESSES:
        address = template.format(batch=batch.pk)
        for method in ("get", "post"):
            response = getattr(anonymous, method)(address)
            assert response.status_code == 302 and response["Location"].startswith("/login/"), (
                method,
                address,
            )
            assert getattr(stranger, method)(address).status_code == 403, (method, address)
    # Holding the guard is not enough for a pay batch: it is hidden without payroll.read.
    for template in ADDRESSES[4:]:
        address = template.format(batch=pay.pk)
        assert config_only.get(address).status_code == 403, address
    # And a stock batch is hidden without catalogue.read.
    assert config_only.get(f"/settings/import/{batch.pk}/").status_code == 403
