"""S10 opening stock: the approved opening count plus opening layers, each a typed opening
document posted through the kernel and the stock ledger; T01 on imported items; T14 (the same
file twice, a repeated source row across files, overlapping openings).

All data is synthetic (``SYN`` labels); expected quantities and costs are written out by hand.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest

from clinic.catalogue import services as catalogue
from clinic.imports import staging
from clinic.imports.models import SourceIdentity, StagedRow, StockOpening
from clinic.imports.testing import CUTOFF, ImportWorld, stock_row
from clinic.inventory.ledger import on_hand
from clinic.inventory.models import Batch, StockLayer, StockMovement
from clinic.operations import periods
from clinic.operations.models import PostedDocument
from clinic.operations.testing import without_identifiers
from clinic.reconciliation.models import Count
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db


def two_items(w: ImportWorld) -> list[dict[str, str]]:
    return [
        stock_row("SYN-R1", "2", code=w.tablets.sku, unit="strip", cost="12.50"),
        stock_row("SYN-R2", "5", code=w.amoxil_250.sku, lot="", expiry="", place="HOLD"),
    ]


CONTROL = {"rows": 2, "unknown_cost_rows": 2, "quantities": {}}


def control_of(w: ImportWorld) -> dict[str, object]:
    """Two strips of ten at 12.50 a strip (25.00) and one row with no cost (G10-06)."""
    return {
        "rows": 2,
        "value_minor": 2500,
        "unknown_cost_rows": 1,
        "quantities": {w.tablets.sku: "20", w.amoxil_250.sku: "5"},
    }


def test_opening_stock_posts_layers_counts_and_identities(import_world: ImportWorld) -> None:
    w = import_world
    batch = w.run("stock", two_items(w), control_of(w))
    assert (batch.status, batch.stage) == ("posted", "approved")

    tablets = Batch.objects.get(item=w.tablets)
    held = Batch.objects.get(item=w.amoxil_250)
    assert (tablets.lot, tablets.expiry_date, tablets.provenance_status) == (
        "SYN-LOT-1",
        date(2027, 6, 30),
        "verified",
    )
    assert (held.lot, held.expiry_precision, held.provenance_status) == (
        "",
        "unknown",
        "unverified",
    )
    assert on_hand(tablets, w.pharmacy) == Decimal(20)
    assert on_hand(held, w.hold) == Decimal(5)

    # One opening document per medicine, each with its opening movements and layers.
    for item, quantity, cost in ((w.tablets, 20, Decimal(125)), (w.amoxil_250, 5, None)):
        opening = StockOpening.objects.get(item=item)
        assert opening.document.doc_type == "imports.opening_stock"
        assert opening.document.posting_date == CUTOFF
        movements = list(StockMovement.objects.filter(document=opening.document))
        assert [(m.kind, m.delta) for m in movements] == [("opening", Decimal(quantity))]
        layer = StockLayer.objects.get(created_by=movements[0])
        expected = Decimal(quantity)
        assert (layer.original, layer.remaining, layer.unit_cost) == (expected, expected, cost)
        assert opening.unknown_cost_lines == (0 if cost else 1)
        # The first period opens from the opening count (S05), not from a register copy.
        count = Count.objects.get(pk=opening.count_id)
        assert count.status == "posted" and count.item_id == item.pk
    # The pack line keeps what was entered: 2 strips of the strip conversion.
    line = StockMovement.objects.get(document=StockOpening.objects.get(item=w.tablets).document)
    assert line.entered_quantity == Decimal(2) and line.conversion is not None

    # Source-to-new-id map: one identity per row, pointing at the layer it opened.
    identities = list(SourceIdentity.objects.filter(batch=batch).order_by("row_number"))
    assert [(i.source_id, i.target_kind) for i in identities] == [
        ("SYN-R1", "inventory.stock_layer"),
        ("SYN-R2", "inventory.stock_layer"),
    ]
    assert identities[0].file_sha256 == batch.source_sha256
    assert {i.target_id for i in identities} == set(
        StockLayer.objects.filter(batch__item__in=[w.tablets, w.amoxil_250]).values_list(
            "pk", flat=True
        )
    )
    # The batch summary document closes the post; it posts no stock of its own.
    summary = PostedDocument.objects.get(doc_type="imports.batch_post.stock")
    assert not StockMovement.objects.filter(document=summary).exists()


def test_t01_imported_pack_lines_survive_a_pack_change(import_world: ImportWorld) -> None:
    w = import_world
    w.run("stock", two_items(w), control_of(w))
    line = StockMovement.objects.get(document=StockOpening.objects.get(item=w.tablets).document)
    before = (line.delta, line.entered_quantity, line.conversion_id)
    # A later pack version does not rewrite the imported opening.
    catalogue.add_pack_version(
        w.authority(w.setup),
        w.tablets,
        pack_label="strip",
        units_per_pack="12",
        effective_from=date(2026, 11, 3),
    )
    line.refresh_from_db()
    assert (line.delta, line.entered_quantity, line.conversion_id) == before
    assert before[:2] == (Decimal(20), Decimal(2))


def test_t01_fractional_quantity_below_the_quantum_is_rejected(import_world: ImportWorld) -> None:
    w = import_world
    batch = w.stage("stock", [stock_row("SYN-R1", "2.5", code=w.amoxil_250.sku)])
    assert w.validate(batch) == {"rejected": 1}
    assert not StockMovement.objects.exists()


def test_same_lot_with_a_different_expiry_is_quarantined(import_world: ImportWorld) -> None:
    w = import_world
    rows = [
        stock_row("SYN-R1", "10", code=w.amoxil_250.sku, lot="SYN-LOT-9", expiry="2027-01-31"),
        stock_row(
            "SYN-R2", "4", code=w.amoxil_250.sku, lot="SYN-LOT-9", expiry="2027-03-31", place="HOLD"
        ),
    ]
    w.run(
        "stock", rows, {"rows": 2, "unknown_cost_rows": 2, "quantities": {w.amoxil_250.sku: "14"}}
    )
    statuses = sorted(
        Batch.objects.filter(item=w.amoxil_250).values_list("provenance_status", flat=True)
    )
    assert statuses == ["quarantined", "verified"]


def test_t14_the_same_file_after_posting_is_refused(import_world: ImportWorld) -> None:
    w = import_world
    rows = two_items(w)
    w.run("stock", rows, control_of(w))
    with pytest.raises(ClinicError) as caught:
        w.stage("stock", rows, name="SYN-again.csv")
    assert "already posted" in caught.value.message
    assert StockMovement.objects.count() == 2


def test_t14_a_repeated_source_row_in_another_file_has_no_effect(
    import_world: ImportWorld,
) -> None:
    w = import_world
    w.run("stock", two_items(w), control_of(w))
    # A new file repeats SYN-R1 (same source id, same values) and adds one new row. The same
    # id with other values is rejected instead (test_staging, D10-30).
    again = [
        stock_row("SYN-R1", "2", code=w.tablets.sku, unit="strip", cost="12.50"),
        stock_row("SYN-R3", "7", code=w.amoxil_500.sku),
    ]
    batch = w.stage("stock", again)
    assert w.validate(batch) == {"duplicate": 1, "valid": 1}
    repeated = StagedRow.objects.get(batch_id=batch.pk, row_number=1)
    assert repeated.mapped["notes"].startswith("Already imported as OST-")
    report = {line.row_number: line.state for line in staging.exception_report(batch)}
    assert report == {1: "duplicate"}
    w.submit(batch)
    assert staging.dry_run(batch)["quantities"] == {w.amoxil_500.sku: "7"}
    w.approve(batch, {"rows": 1, "unknown_cost_rows": 1, "quantities": {w.amoxil_500.sku: "7"}})
    w.post(batch)
    assert on_hand(Batch.objects.get(item=w.tablets), w.pharmacy) == Decimal(20)
    assert StockOpening.objects.count() == 3
    assert SourceIdentity.objects.filter(source_id="SYN-R1").count() == 1


def test_t14_a_file_of_only_repeated_rows_cannot_be_submitted(import_world: ImportWorld) -> None:
    w = import_world
    w.run("stock", two_items(w), control_of(w))
    batch = w.stage(
        "stock",
        [stock_row("SYN-R2", "5", code=w.amoxil_250.sku, lot="", expiry="", place="HOLD")],
        name="SYN-again.csv",
    )
    assert w.validate(batch) == {"duplicate": 1}
    with pytest.raises(ClinicError):
        w.submit(batch)


def test_t14_overlapping_openings_of_one_medicine(import_world: ImportWorld) -> None:
    w = import_world
    first = w.stage("stock", [stock_row("SYN-A1", "10", code=w.amoxil_500.sku)])
    second = w.stage("stock", [stock_row("SYN-B1", "12", code=w.amoxil_500.sku)])
    for batch in (first, second):
        w.validate(batch)
        w.submit(batch)
        w.approve(
            batch,
            {
                "rows": 1,
                "unknown_cost_rows": 1,
                "quantities": {
                    w.amoxil_500.sku: staging.dry_run(batch)["quantities"][w.amoxil_500.sku]
                },
            },
        )
    w.post(first)
    # The second opening of the same medicine is refused whole when posted.
    with pytest.raises(ClinicError) as caught:
        w.post(second)
    assert "first record" in caught.value.message
    second.refresh_from_db()
    assert second.status == "draft"
    assert on_hand(Batch.objects.get(item=w.amoxil_500), w.pharmacy) == Decimal(10)
    # And a newly staged one is rejected at validation.
    third = w.stage("stock", [stock_row("SYN-C1", "9", code=w.amoxil_500.sku)])
    assert w.validate(third) == {"rejected": 1}


def test_overlapping_holdings_in_one_file_are_rejected(import_world: ImportWorld) -> None:
    w = import_world
    batch = w.stage(
        "stock",
        [
            stock_row("SYN-R1", "10", code=w.amoxil_500.sku),
            stock_row("SYN-R2", "4", code=w.amoxil_500.sku),
        ],
    )
    assert w.validate(batch) == {"valid": 1, "rejected": 1}


def test_dry_run_must_agree_with_the_control_sheet(import_world: ImportWorld) -> None:
    w = import_world
    batch = w.stage("stock", two_items(w))
    w.validate(batch)
    w.submit(batch)
    with pytest.raises(ClinicError) as caught:
        w.approve(
            batch, control_of(w) | {"quantities": {w.tablets.sku: "21", w.amoxil_250.sku: "5"}}
        )
    assert caught.value.code == ErrorCode.INVALID_VALUE
    # G10-05: no figure is named, the file's or the control's.
    shown = without_identifiers(caught.value.message)
    assert w.tablets.sku not in shown and "21" not in shown
    assert "disagree" in caught.value.message
    batch.refresh_from_db()
    assert batch.stage == "submitted" and batch.sheet == {}
    assert not PostedDocument.objects.filter(doc_type__startswith="imports.").exists()


def test_the_preparer_cannot_approve_or_post(import_world: ImportWorld) -> None:
    w = import_world
    batch = w.stage("stock", two_items(w))
    w.validate(batch)
    w.submit(batch)
    with pytest.raises(ClinicError) as caught:
        w.approve(batch, control_of(w), user=w.preparer)
    assert caught.value.code == ErrorCode.FORBIDDEN
    w.approve(batch, control_of(w))
    with pytest.raises(ClinicError) as caught:
        w.post(batch, user=w.preparer)
    assert caught.value.code == ErrorCode.FORBIDDEN
    assert not StockMovement.objects.exists()


def test_post_needs_approval(import_world: ImportWorld) -> None:
    w = import_world
    batch = w.stage("stock", two_items(w))
    w.validate(batch)
    w.submit(batch)
    with pytest.raises(ClinicError):
        w.post(batch)
    assert not StockMovement.objects.exists()


def test_a_closed_cutoff_period_is_refused(import_world: ImportWorld) -> None:
    w = import_world
    batch = w.stage("stock", two_items(w))
    w.validate(batch)
    w.submit(batch)
    w.approve(batch, control_of(w))
    periods.close_period(w.authority(w.reviewer), through=CUTOFF, reason="SYN month end")
    with pytest.raises(ClinicError) as caught:
        w.post(batch)
    assert caught.value.code == ErrorCode.PERIOD_CLOSED
    assert not StockMovement.objects.exists()


def test_cutoff_before_closed_boundary_refused_at_approval(import_world: ImportWorld) -> None:
    w = import_world
    batch = w.stage("stock", two_items(w), cutoff=CUTOFF - timedelta(days=1))
    w.validate(batch)
    w.submit(batch)
    periods.close_period(w.authority(w.reviewer), through=CUTOFF, reason="SYN month end")
    with pytest.raises(ClinicError) as caught:
        w.approve(batch, control_of(w))
    assert caught.value.code == ErrorCode.PERIOD_CLOSED
