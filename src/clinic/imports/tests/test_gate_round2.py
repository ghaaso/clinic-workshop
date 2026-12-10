"""Regression tests for the S10 gate round 2 items (docs/tasks/s10-import/evidence/gate-round-2.md).

All data is synthetic (``SYN`` labels, invented names); expected figures are worked out by hand.
"""

from __future__ import annotations

import uuid

import pytest

from clinic.finance.tests.test_money_screens import signed_in
from clinic.identity.testing import Clock
from clinic.imports import cutover, openings, staging, views
from clinic.imports.models import ColumnMapping, SourceFile, StagedBatch
from clinic.imports.testing import (
    CUTOFF,
    ImportWorld,
    cash_row,
    csv_bytes,
    stock_row,
    supplier_row,
)
from clinic.purchasing.models import Supplier
from clinic.shared.errors import ClinicError

pytestmark = pytest.mark.django_db

DISAGREE = "The control sheet's figures and the file disagree"


@pytest.fixture
def w(import_world: ImportWorld) -> ImportWorld:
    return import_world


def _submitted(w: ImportWorld, target: str, rows: list[dict[str, str]]) -> StagedBatch:
    batch = w.stage(target, rows)
    w.validate(batch)
    return w.submit(batch)


# --- G10-05: an abandoned batch that was never approved stays blind ----------------------------


def test_an_abandoned_batch_does_not_show_its_figures_to_the_approver_of_its_restaging(
    w: ImportWorld, password: str, frozen_clock: Clock
) -> None:
    rows = [stock_row("SYN-R1", "20", code=w.tablets.sku)]
    first = _submitted(w, "stock", rows)
    reviewer = signed_in(w.reviewer, password, frozen_clock)
    address = f"/settings/import/{first.pk}/"
    assert "Dry run hidden" in reviewer.get(address).content.decode()
    first.refresh_from_db()
    staging.abandon(w.authority(), first.pk, first.version, reason="SYN restage")
    # B1 is abandoned: still no dry run, count, row or cell for the second person.
    html = reviewer.get(address).content.decode()
    assert "Dry run hidden" in html and w.tablets.sku not in html
    assert "<dt>Valid</dt>" not in html
    assert reviewer.get(f"{address}rows/1/").status_code == 403
    # The same file staged again as B2 is blind as well until approved.
    second = _submitted(w, "stock", rows)
    assert "Dry run hidden" in reviewer.get(f"/settings/import/{second.pk}/").content.decode()
    w.approve(second, {"rows": 1, "unknown_cost_rows": 1, "quantities": {w.tablets.sku: "20"}})
    # Once approved, the figures were signed blind and are shown.
    assert "Dry run hidden" not in reviewer.get(f"/settings/import/{second.pk}/").content.decode()


# --- G10-03: headers ---------------------------------------------------------------------------


def test_a_mapping_header_must_be_synthetic(w: ImportWorld) -> None:
    columns = dict(w.mapping("supplier").columns) | {"supplier": "Kemar Traders balance"}
    with pytest.raises(ClinicError) as refused:
        staging.create_mapping(
            w.authority(),
            source_code="SYN-SUP-2",
            target="supplier",
            columns=columns,
            date_format="YYYY-MM-DD",
            source_form="SYN supplier book",
        )
    assert "column header 'Kemar Traders balance' must be synthetic" in refused.value.message
    assert not ColumnMapping.objects.filter(source_code="SYN-SUP-2").exists()


def test_a_file_header_over_an_empty_unmapped_column_must_be_synthetic(w: ImportWorld) -> None:
    rows = [stock_row("SYN-R1", "20", code=w.tablets.sku) | {"Dana Kerrow": ""}]
    with pytest.raises(ClinicError) as refused:
        w.stage("stock", rows)
    assert "column header 'Dana Kerrow' must be synthetic" in refused.value.message
    assert not SourceFile.objects.exists()
    # The same column named synthetically, and empty, is kept harmlessly.
    w.stage("stock", [stock_row("SYN-R1", "20", code=w.tablets.sku) | {"SYN spare": ""}])


# --- G10-06: both ways, and the kind and counterparty of every supplier file --------------------


def test_the_unknown_cost_count_and_value_are_compared_both_ways(w: ImportWorld) -> None:
    # Every row has a cost (4 tablets at 0.001 each: 0.4 minor units, so the value rounds to
    # 0); a control claiming one unknown-cost row is refused, though the value agrees.
    rows = [stock_row("SYN-R1", "4", code=w.tablets.sku, cost="0.001")]
    batch = _submitted(w, "stock", rows)
    totals = staging.dry_run(batch)
    assert (totals["unknown_cost_rows"], totals["value_minor"]) == (0, 0)
    quantities = {w.tablets.sku: "4"}
    with pytest.raises(ClinicError) as refused:
        w.approve(batch, {"rows": 1, "quantities": quantities, "value_minor": 0,
                          "unknown_cost_rows": 1})  # fmt: skip
    assert DISAGREE in refused.value.message
    # A value on the control for a file with no known cost is refused too.
    unknown = _submitted(w, "stock", [stock_row("SYN-R2", "5", code=w.amoxil_250.sku)])
    with pytest.raises(ClinicError):
        w.approve(unknown, {"rows": 1, "quantities": {w.amoxil_250.sku: "5"},
                            "unknown_cost_rows": 1, "value_minor": 0})  # fmt: skip
    w.approve(unknown, {"rows": 1, "quantities": {w.amoxil_250.sku: "5"}, "unknown_cost_rows": 1})
    w.approve(batch, {"rows": 1, "quantities": quantities, "value_minor": 0})


def test_a_single_supplier_file_signs_its_kind_and_supplier(w: ImportWorld) -> None:
    batch = _submitted(w, "supplier", [supplier_row("SYN-S1", w.supplier_a.name, "10.00",
                                                    kind="advance")])  # fmt: skip
    for control in (
        {"rows": 1, "amount_minor": 1000},  # the total only
        {"rows": 1, "amount_minor": 1000, "by_kind": {"payable": 1000},
         "by_supplier": {w.supplier_a.name: 1000}},  # the opposite money effect
        {"rows": 1, "amount_minor": 1000, "by_kind": {"advance": 1000},
         "by_supplier": {w.supplier_b.name: 1000}},  # another counterparty
    ):  # fmt: skip
        with pytest.raises(ClinicError) as refused:
            w.approve(batch, control)
        assert DISAGREE in refused.value.message
    w.approve(batch, {"rows": 1, "amount_minor": 1000, "by_kind": {"advance": 1000},
                      "by_supplier": {w.supplier_a.name: 1000}})  # fmt: skip


def test_a_mistyped_kind_on_the_control_form_is_named(w: ImportWorld) -> None:
    batch = _submitted(w, "supplier", [supplier_row("SYN-S1", w.supplier_a.name, "10.00")])
    with pytest.raises(ClinicError) as refused:
        views._control_from(batch, 1, "10.00\npayabel = 10.00")
    assert "'payabel' is neither a kind" in refused.value.message
    control = views._control_from(batch, 1, f"10.00\npayable = 10.00\n{w.supplier_a.name} = 10.00")
    assert control["by_kind"] == {"payable": 1000}
    assert control["by_supplier"] == {w.supplier_a.name: 1000}


# --- P3 items ----------------------------------------------------------------------------------


def test_renaming_a_supplier_after_posting_is_not_a_difference(w: ImportWorld) -> None:
    control = {"rows": 1, "amount_minor": 1000, "by_kind": {"payable": 1000},
               "by_supplier": {w.supplier_a.name: 1000}}  # fmt: skip
    batch = w.run("supplier", [supplier_row("SYN-S1", w.supplier_a.name, "10.00")], control)
    Supplier.objects.filter(pk=w.supplier_a.pk).update(name="SYN Supplier renamed")
    sheet = cutover.reconciliation_sheet(w.authority(w.reviewer), batch.pk)
    assert sheet["posted"]["by_supplier"] == {w.supplier_a.name: 1000}
    assert sheet["posted_differences"] == {}


def test_an_unexpected_control_line_is_listed_and_the_cutover_page_still_draws(
    w: ImportWorld, password: str, frozen_clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    w.run("cash", [cash_row("SYN-C1", w.till.account.code, "250.00")],
          {"rows": 1, "amount_minor": 25000})  # fmt: skip
    code = openings.CASH_OPENING.code
    # As if a non-opening document type had posted there.
    monkeypatch.setattr(cutover, "OPENING_DOCUMENT_TYPES", cutover.OPENING_DOCUMENT_TYPES - {code})
    assert cutover.opening_control_disclosure() == {f"Unexpected: {code}": -25000}
    response = signed_in(w.reviewer, password, frozen_clock).get("/settings/import/cutover/")
    assert response.status_code == 200
    assert "it is a defect" in response.content.decode()


def test_a_visible_and_a_hidden_open_import_block_the_cutover_in_the_same_words(
    w: ImportWorld,
) -> None:
    w.run("cash", [cash_row("SYN-C1", w.till.account.code, "250.00")],
          {"rows": 1, "amount_minor": 25000})  # fmt: skip
    w.stage("cash", [cash_row("SYN-C3", w.till.account.code, "1.00")], cutoff=CUTOFF)
    with pytest.raises(ClinicError) as refused:
        cutover.declare_cutover(
            w.ctx(w.reviewer),
            key=uuid.uuid4(),
            group="cash",
            cutover_date=CUTOFF,
            superseded_sources="SYN cash book",
        )
    assert refused.value.message == (
        "This group cannot be cut over yet: an import of it is not finished."
    )


def test_the_reconciliation_sheet_says_what_is_not_yet_guarded(
    w: ImportWorld, password: str, frozen_clock: Clock
) -> None:
    batch = w.run("cash", [cash_row("SYN-C1", w.till.account.code, "250.00")],
                  {"rows": 1, "amount_minor": 25000})  # fmt: skip
    html = signed_in(w.reviewer, password, frozen_clock).get(f"/settings/import/{batch.pk}/sheet/")
    # Changed with the opening cutoff guards (G10-20, D10-40): the sheet said "Not yet
    # guarded"; it now says what is guarded and what is still open.
    assert html.status_code == 200 and "Still open:" in html.content.decode()


def test_history_approval_takes_no_source_only_field(w: ImportWorld) -> None:
    rows = [{"Ref": "SYN-H1", "Medicine": "SYN Paracetamol", "Date": "2026-10-01",
             "Entry": "SYN in 10"}]  # fmt: skip
    batch = _submitted(w, "history", rows)
    w.approve(batch, {"rows": 1, "source_only_rows": 99})
    batch.refresh_from_db()
    assert "source_only_rows" not in batch.sheet["control"]


def test_every_cell_of_a_row_is_shown_to_its_preparer(
    w: ImportWorld, password: str, frozen_clock: Clock
) -> None:
    row = stock_row("SYN-R1", "x", code=w.tablets.sku) | {"Strength": "", "Form": "", "Method": ""}
    chosen = w.mapping(
        "stock",
        dict(w.mapping("stock").columns)
        | {"strength": "Strength", "form": "Form", "method": "Method"},
        code="SYN-STOCK-WIDE",
    )
    batch = staging.stage(
        w.authority(), mapping_id=chosen.pk, content=csv_bytes([row]), name="SYN-wide.csv",
        cutoff_date=CUTOFF,
    )  # fmt: skip
    w.validate(batch)
    html = (
        signed_in(w.preparer, password, frozen_clock)
        .get(f"/settings/import/{batch.pk}/rows/1/")
        .content.decode()
    )
    assert len(row) == 13
    for header in row:
        assert f"<dt>{header}</dt>" in html, header
