"""S10 approval, cutover and the source ledger: the signed reconciliation sheet, the source-to-
new-id map, register history kept source-only and visible, and one authoritative record per
group from the cutover date.

All data is synthetic (``SYN`` labels); expected values are written out by hand.
"""

from __future__ import annotations

import uuid
from datetime import date, timedelta

import pytest

from clinic.identity.models import User
from clinic.imports import cutover, staging
from clinic.imports.models import Cutover, SourceIdentity
from clinic.imports.testing import (
    CUTOFF,
    ImportWorld,
    cash_row,
    make_person,
    pay_row,
    stock_row,
    supplier_row,
)
from clinic.operations.kernel import Outcome
from clinic.operations.models import PostedDocument
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db

HISTORY = [
    {"Ref": "SYN-H1", "Medicine": "SYN Paracetamol", "Date": "2026-10-01", "Entry": "SYN in 10"},
    {"Ref": "SYN-H2", "Medicine": "SYN Paracetamol", "Date": "2026-10-03", "Entry": "SYN out 4"},
]


def stock_batch(w: ImportWorld) -> object:
    return w.run(
        "stock",
        [stock_row("SYN-R1", "20", code=w.tablets.sku, cost="1.25")],
        {"rows": 1, "value_minor": 2500, "quantities": {w.tablets.sku: "20"}},
    )


def declare(
    w: ImportWorld, group: str = "stock", *, user: User | None = None, on: date = CUTOFF
) -> Outcome:
    return cutover.declare_cutover(
        w.ctx(user),
        key=uuid.uuid4(),
        group=group,
        cutover_date=on,
        superseded_sources="SYN stock register; SYN purchase register",
    )


def test_reconciliation_sheet_is_signed_and_read_back(import_world: ImportWorld) -> None:
    w = import_world
    batch = stock_batch(w)
    sheet = cutover.reconciliation_sheet(w.authority(w.reviewer), batch.pk)  # type: ignore[attr-defined]
    signed = sheet["sheet"]
    assert signed["cutoff"] == "2026-11-02"
    assert signed["control"] == {
        "rows": 1,
        "value_minor": 2500,
        "quantities": {w.tablets.sku: "20"},
    }
    assert signed["differences"] == {} and signed["exceptions"] == []
    assert signed["signed_by"] == str(w.reviewer.pk)
    assert signed["status"].startswith("Synthetic")
    assert sheet["posted"]["quantities"] == {w.tablets.sku: "20"}
    assert sheet["posted_differences"] == {}


def test_money_sheet_reads_the_ledger_back(import_world: ImportWorld) -> None:
    w = import_world
    batch = w.run(
        "cash",
        [cash_row("SYN-C1", w.till.account.code, "250.00")],
        {"rows": 1, "amount_minor": 25000},
    )
    sheet = cutover.reconciliation_sheet(w.authority(w.reviewer), batch.pk)
    assert sheet["posted"]["amount_minor"] == 25000
    assert sheet["opening_control"]["credit_minor"] == 25000
    assert sheet["posted_differences"] == {}


def test_history_rows_are_source_only_and_visible(import_world: ImportWorld) -> None:
    w = import_world
    batch = w.stage("history", HISTORY)
    assert w.validate(batch) == {"source_only": 2}
    w.submit(batch)
    w.approve(batch, {"rows": 2})
    w.post(batch)
    entries = [e for e in cutover.source_ledger(w.authority()) if e.batch_id == batch.pk]
    assert [(e.source_id, e.target_kind) for e in entries] == [
        ("SYN-H1", "source_only"),
        ("SYN-H2", "source_only"),
    ]
    summary = PostedDocument.objects.get(doc_type="imports.batch_post.stock")
    assert {e.document for e in entries} == {summary.number}
    # Re-importing the same history row in another file changes nothing; the same source id
    # with other content is rejected, never a duplicate (a correction is not a re-import).
    again = w.stage("history", [HISTORY[0], HISTORY[1] | {"Entry": "SYN in 10 (copy)"}])
    assert w.validate(again) == {"duplicate": 1, "rejected": 1}


def test_source_ledger_maps_every_row_and_hides_restricted_rows(
    import_world: ImportWorld,
) -> None:
    w = import_world
    stock_batch(w)
    w.run(
        "pay",
        [pay_row("SYN-P1", w.employee.staff_code, "300.00")],
        {"rows": 1, "amount_minor": 30000},
    )
    w.run(
        "cash",
        [
            cash_row("SYN-C1", w.till.account.code, "250.00"),
            cash_row("SYN-C2", w.salary.account.code, "900.00"),
        ],
        {"rows": 2, "amount_minor": 115000,
         "by_account": {w.till.account.code: 25000, w.salary.account.code: 90000}},
    )  # fmt: skip
    full = {e.source_id for e in cutover.source_ledger(w.authority(w.reviewer))}
    assert full == {"SYN-R1", "SYN-P1", "SYN-C1", "SYN-C2"}
    assert len(full) == SourceIdentity.objects.count()
    viewer = make_person("syn-viewer-s10", ["clinic.configure", "catalogue.read"], w.at)
    assert {e.source_id for e in cutover.source_ledger(w.authority(viewer))} == {"SYN-R1"}
    # G10-08, G10-13: a cash reader without cash.full sees no row of the batch that named a
    # salary account, its ordinary till row included.
    closer = make_person("syn-closer-s10", ["clinic.configure", "cash.close"], w.at)
    assert {e.source_id for e in cutover.source_ledger(w.authority(closer))} == set()


def test_cutover_is_declared_once_by_the_reviewer(import_world: ImportWorld) -> None:
    w = import_world
    stock_batch(w)
    with pytest.raises(ClinicError) as caught:
        declare(w, user=w.preparer)
    assert caught.value.code == ErrorCode.FORBIDDEN
    with pytest.raises(ClinicError):
        declare(w, on=CUTOFF - timedelta(days=1))
    with pytest.raises(ClinicError):
        declare(w, on=w.at.date() + timedelta(days=1))
    outcome = declare(w)
    made = Cutover.objects.get(group="stock")
    assert (made.cutover_date, made.declared_by_id) == (CUTOFF, w.reviewer.pk)
    assert made.document.number == outcome.document_number
    assert made.document.doc_type == "imports.cutover.stock"
    with pytest.raises(ClinicError) as again:
        declare(w, user=w.second_reviewer)
    assert again.value.code == ErrorCode.VERSION_CONFLICT
    # After cutover the group takes no further openings.
    with pytest.raises(ClinicError) as refused:
        w.stage("stock", [stock_row("SYN-R9", "3", code=w.amoxil_500.sku)])
    assert "cut over" in refused.value.message


def test_cutover_needs_a_posted_import_and_none_open(import_world: ImportWorld) -> None:
    w = import_world
    with pytest.raises(ClinicError):
        declare(w, "supplier")
    w.run(
        "supplier",
        [supplier_row("SYN-S1", w.supplier_a.name, "10.00")],
        {
            "rows": 1,
            "amount_minor": 1000,
            "by_kind": {"payable": 1000},
            "by_supplier": {w.supplier_a.name: 1000},
        },
    )
    open_batch = w.stage("supplier", [supplier_row("SYN-S2", w.supplier_b.name, "5.00")])
    with pytest.raises(ClinicError) as caught:
        declare(w, "supplier")
    assert "not finished" in caught.value.message
    open_batch.refresh_from_db()
    staging.abandon(w.authority(), open_batch.pk, open_batch.version, reason="SYN not needed")
    declare(w, "supplier")
    assert Cutover.objects.filter(group="supplier").exists()


def test_cutover_of_pay_is_restricted(import_world: ImportWorld) -> None:
    w = import_world
    w.run(
        "pay",
        [pay_row("SYN-P1", w.employee.staff_code, "300.00")],
        {"rows": 1, "amount_minor": 30000},
    )
    outcome = declare(w, "pay")
    document = PostedDocument.objects.get(pk=outcome.document_id)
    assert document.classification == "restricted"
    viewer = make_person("syn-viewer2-s10", ["clinic.configure", "catalogue.read"], w.at)
    assert [c.group for c in cutover.cutovers(w.authority(viewer))] == []
    assert [c.group for c in cutover.cutovers(w.authority(w.reviewer))] == ["pay"]


def test_opening_control_carries_only_opening_documents(import_world: ImportWorld) -> None:
    w = import_world
    w.run(
        "supplier",
        [supplier_row("SYN-S1", w.supplier_a.name, "10.00")],
        {
            "rows": 1,
            "amount_minor": 1000,
            "by_kind": {"payable": 1000},
            "by_supplier": {w.supplier_a.name: 1000},
        },
    )
    w.run(
        "cash",
        [cash_row("SYN-C1", w.till.account.code, "250.00")],
        {"rows": 1, "amount_minor": 25000},
    )
    w.run(
        "pay",
        [pay_row("SYN-P1", w.employee.staff_code, "300.00")],
        {"rows": 1, "amount_minor": 30000},
    )
    assert cutover.opening_control_disclosure() == {
        "finance.supplier_opening": 1000,
        "imports.cash_opening": -25000,
        "imports.pay_opening": 30000,
    }
