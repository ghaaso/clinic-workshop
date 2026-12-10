"""S10 staging, mapping and validation: explicit versioned mappings, kept originals, per-row
errors and the exception report, explicit duplicate mapping, source row identities (T14 part 1).

All files are synthetic and written row by row here (``SYN`` labels); expected values are
written out by hand.
"""

from __future__ import annotations

import hashlib

import pytest
from django.db import DatabaseError, IntegrityError, transaction

from clinic.imports import staging
from clinic.imports.models import ColumnMapping, SourceFile, StagedBatch, StagedRow
from clinic.imports.testing import (
    CUTOFF,
    STOCK_COLUMNS,
    ImportWorld,
    cash_row,
    csv_bytes,
    make_person,
    pay_row,
    stock_row,
    supplier_row,
)
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db


def states(batch: object) -> dict[int, str]:
    return dict(
        StagedRow.objects.filter(batch_id=batch.pk).values_list("row_number", "state")  # type: ignore[attr-defined]
    )


def row(batch: object, number: int) -> StagedRow:
    return StagedRow.objects.get(batch_id=batch.pk, row_number=number)  # type: ignore[attr-defined]


# --- mappings ---------------------------------------------------------------------------------


def test_mapping_is_explicit_versioned_and_fixed(import_world: ImportWorld) -> None:
    w = import_world
    first = w.mapping("stock")
    second = w.mapping("stock", columns={**STOCK_COLUMNS, "unit_cost": "Price"})
    assert (first.source_code, first.version, second.version) == ("SYN-STOCK-SHEET", 1, 2)
    assert first.label == "SYN-STOCK-SHEET v1"
    assert first.columns["quantity"] == "Qty" and second.columns["unit_cost"] == "Price"
    # A mapping is history once made: its columns cannot change.
    with pytest.raises(IntegrityError), transaction.atomic():
        ColumnMapping.objects.filter(pk=first.pk).update(columns={"quantity": "Other"})


@pytest.mark.parametrize(
    ("code", "columns", "message"),
    [
        ("CLINIC-REG", STOCK_COLUMNS, "SYN-"),
        ("SYN-X", {"source_id": "Ref"}, "Map these fields"),
        ("SYN-X", {**STOCK_COLUMNS, "unit_cost": "Qty"}, "two fields"),
        ("SYN-X", {**STOCK_COLUMNS, "colour": "Colour"}, "not a field"),
    ],
)
def test_mapping_refusals(
    import_world: ImportWorld, code: str, columns: dict[str, str], message: str
) -> None:
    with pytest.raises(ClinicError) as caught:
        staging.create_mapping(
            import_world.authority(),
            source_code=code,
            target="stock",
            columns=columns,
            date_format="YYYY-MM-DD",
            source_form="SYN",
        )
    assert message in caught.value.message


def test_staging_needs_the_guard(import_world: ImportWorld) -> None:
    w = import_world
    outsider = make_person("syn-outsider-s10", ["catalogue.read"], w.at)
    with pytest.raises(ClinicError) as caught:
        w.stage("stock", [stock_row("SYN-R1", "1", code=w.tablets.sku)], user=outsider)
    assert caught.value.code == ErrorCode.FORBIDDEN


# --- the file ---------------------------------------------------------------------------------


def test_original_is_kept_with_its_hash(import_world: ImportWorld) -> None:
    w = import_world
    rows = [stock_row("SYN-R1", "20", code=w.tablets.sku)]
    batch = w.stage("stock", rows, name="C:\\syn\\SYN stock.csv")
    source = SourceFile.objects.get(pk=batch.source_file_id)
    content = csv_bytes(rows)
    assert bytes(source.content) == content
    assert source.sha256 == hashlib.sha256(content).hexdigest() == batch.source_sha256
    assert source.name == batch.source_name == "SYN stock.csv"
    assert batch.mapping_version == "SYN-STOCK-SHEET v1"
    assert row(batch, 1).data == rows[0]
    # The runtime role may not update a kept original at all (and a trigger refuses it too).
    with pytest.raises(DatabaseError), transaction.atomic():
        SourceFile.objects.filter(pk=source.pk).update(name="changed.csv")


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (b"", "empty"),
        ("Ref,Qty\nSYN-1,caf\xe9\n".encode("latin-1"), "UTF-8"),
        (b"Ref,Ref,Qty\nSYN-1,SYN-2,1\n", "same header"),
        (b"Ref,Qty\n", "no rows"),
        (b"Ref,Code,Medicine\nSYN-1,X,Y\n", "lacks the mapped columns"),
    ],
)
def test_unreadable_files_are_refused(
    import_world: ImportWorld, content: bytes, message: str
) -> None:
    w = import_world
    with pytest.raises(ClinicError) as caught:
        staging.stage(
            w.authority(),
            mapping_id=w.mapping("stock").pk,
            content=content,
            name="SYN.csv",
            cutoff_date=CUTOFF,
        )
    assert message in caught.value.message
    assert not SourceFile.objects.exists()


def test_future_cutoff_is_refused(import_world: ImportWorld) -> None:
    w = import_world
    with pytest.raises(ClinicError):
        w.stage(
            "stock",
            [stock_row("SYN-R1", "1", code=w.tablets.sku)],
            cutoff=w.at.date().replace(day=w.at.day + 1),
        )


def test_same_file_twice_is_refused(import_world: ImportWorld) -> None:
    """T14: re-importing the same file has zero new effect; it is refused at staging."""
    w = import_world
    rows = [stock_row("SYN-R1", "20", code=w.tablets.sku)]
    w.stage("stock", rows)
    with pytest.raises(ClinicError) as caught:
        w.stage("stock", rows, name="SYN-renamed.csv")
    assert "already staged" in caught.value.message
    assert SourceFile.objects.count() == 1


# --- per-row validation -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("changes", "fragment"),
    [
        ({"Unit": "SYN-BOTTLE"}, "neither this medicine's stock unit nor a pack"),
        ({"Qty": "2.0.0"}, "number"),
        ({"Qty": "0.5"}, ""),
        ({"Expiry": "31/02/2027"}, "not a date"),
        ({"Cost": "-1"}, ""),
        ({"Cost": "1.234567891"}, "six decimal places"),
        ({"Place": "SYN-NOWHERE"}, "No active location"),
        ({"Code": "SYN-UNKNOWN"}, "No catalogue item has this code"),
        ({"Lot": "", "Expiry": ""}, "hold location"),
    ],
)
def test_invalid_values_are_rejected_and_stay_rejected(
    import_world: ImportWorld, changes: dict[str, str], fragment: str
) -> None:
    w = import_world
    bad = stock_row("SYN-R1", "20", code=w.tablets.sku, cost="1.25") | changes
    batch = w.stage("stock", [bad, stock_row("SYN-R2", "5", code=w.amoxil_250.sku)])
    assert w.validate(batch) == {"rejected": 1, "valid": 1}
    assert row(batch, 1).errors and fragment in "; ".join(row(batch, 1).errors)
    # A rejected value is not mapped away: validating again changes nothing.
    assert w.validate(batch) == {"rejected": 1, "valid": 1}
    batch.refresh_from_db()
    with pytest.raises(ClinicError) as caught:
        staging.decide(
            w.authority(), batch.pk, batch.version, row_number=1, item_id=str(w.tablets.pk)
        )
    assert "stays rejected" in caught.value.message
    batch.refresh_from_db()
    with pytest.raises(ClinicError) as caught:
        staging.submit(w.authority(), batch.pk, batch.version)
    assert caught.value.code == ErrorCode.INVALID_VALUE


def test_pack_quantity_and_cost_convert_to_stock_units(import_world: ImportWorld) -> None:
    w = import_world
    batch = w.stage(
        "stock", [stock_row("SYN-R1", "2", code=w.tablets.sku, unit="strip", cost="12.50")]
    )
    w.validate(batch)
    mapped = row(batch, 1).mapped
    # 2 strips of 10 = 20 tablets; 12.50 a strip = 1.25 a tablet = 125 minor units of LCU/2.
    assert (mapped["base_quantity"], mapped["cost_per_base"]) == ("20", "125")


def test_missing_cost_stays_unknown(import_world: ImportWorld) -> None:
    w = import_world
    batch = w.stage(
        "stock",
        [
            stock_row("SYN-R1", "20", code=w.tablets.sku),
            stock_row("SYN-R2", "5", code=w.amoxil_250.sku, cost="unknown"),
        ],
    )
    assert w.validate(batch) == {"valid": 2}
    assert row(batch, 1).mapped["cost_per_base"] == row(batch, 2).mapped["cost_per_base"] == ""
    assert "Cost unknown" in row(batch, 1).mapped["notes"]
    assert staging.dry_run(batch)["unknown_cost_rows"] == 2


def test_duplicate_medicine_names_stay_unresolved_until_mapped(import_world: ImportWorld) -> None:
    w = import_world
    by_name = w.mapping(
        "stock",
        columns={k: v for k, v in STOCK_COLUMNS.items() if k != "item_sku"},
        code="SYN-NAMED",
    )
    name = w.amoxil_250.display_name
    batch = w.stage("stock", [stock_row("SYN-R1", "5", name=name)], chosen=by_name)
    assert w.validate(batch) == {"unresolved": 1}
    unresolved = row(batch, 1)
    assert set(unresolved.mapped["candidates"].split(",")) == {
        str(w.amoxil_250.pk),
        str(w.amoxil_500.pk),
    }
    assert "Several items share this name" in unresolved.mapped["notes"]
    assert [line.state for line in staging.exception_report(batch)] == ["unresolved"]
    batch.refresh_from_db()
    with pytest.raises(ClinicError):
        staging.submit(w.authority(), batch.pk, batch.version)
    # Only a listed candidate may be chosen.
    with pytest.raises(ClinicError) as caught:
        staging.decide(
            w.authority(), batch.pk, batch.version, row_number=1, item_id=str(w.tablets.pk)
        )
    assert "listed items" in caught.value.message
    batch.refresh_from_db()
    decided = staging.decide(
        w.authority(), batch.pk, batch.version, row_number=1, item_id=str(w.amoxil_500.pk)
    )
    assert decided.state == "valid" and decided.mapped["item"] == str(w.amoxil_500.pk)
    assert decided.decided_by_id == w.preparer.pk


def test_strength_column_narrows_the_match(import_world: ImportWorld) -> None:
    w = import_world
    by_name = w.mapping(
        "stock",
        columns={k: v for k, v in STOCK_COLUMNS.items() if k != "item_sku"} | {"strength": "Str"},
        code="SYN-NAMED-STR",
    )
    data = stock_row("SYN-R1", "5", name=w.amoxil_250.display_name) | {"Str": "250 mg"}
    data.pop("Code")
    batch = w.stage("stock", [data], chosen=by_name)
    assert w.validate(batch) == {"valid": 1}
    assert row(batch, 1).mapped["item"] == str(w.amoxil_250.pk)


def test_ambiguous_supplier_stays_draft_until_mapped(import_world: ImportWorld) -> None:
    w = import_world
    batch = w.stage("supplier", [supplier_row("SYN-S1", "SYN Unknown Supplier", "10.00")])
    assert w.validate(batch) == {"unresolved": 1}
    batch.refresh_from_db()
    decided = staging.decide(
        w.authority(), batch.pk, batch.version, row_number=1, supplier_id=str(w.supplier_a.pk)
    )
    assert decided.state == "valid"


def test_excluded_rows_are_conscious_and_recorded(import_world: ImportWorld) -> None:
    w = import_world
    batch = w.stage(
        "stock",
        [
            stock_row("SYN-R1", "20", code=w.tablets.sku),
            stock_row("SYN-R2", "x", code=w.amoxil_250.sku),
        ],
    )
    w.validate(batch)
    batch.refresh_from_db()
    with pytest.raises(ClinicError):
        staging.decide(w.authority(), batch.pk, batch.version, row_number=2, exclude_reason=" ")
    excluded = staging.decide(
        w.authority(),
        batch.pk,
        batch.version,
        row_number=2,
        exclude_reason="SYN illegible quantity; recount next week",
    )
    assert excluded.state == "excluded"
    assert excluded.decision == {"exclude": "SYN illegible quantity; recount next week"}
    report = staging.exception_report(batch)
    assert [(line.row_number, line.state) for line in report] == [(2, "excluded")]
    submitted = w.submit(batch)
    assert submitted.stage == "submitted"
    assert staging.dry_run(submitted)["rows"] == 1


def test_only_the_preparer_works_the_batch(import_world: ImportWorld) -> None:
    w = import_world
    batch = w.stage("stock", [stock_row("SYN-R1", "20", code=w.tablets.sku)])
    with pytest.raises(ClinicError) as caught:
        w.validate(batch, user=w.reviewer)
    assert caught.value.code == ErrorCode.FORBIDDEN


def test_a_stale_version_is_refused(import_world: ImportWorld) -> None:
    w = import_world
    batch = w.stage("stock", [stock_row("SYN-R1", "20", code=w.tablets.sku)])
    stale = batch.version
    w.validate(batch)
    with pytest.raises(ClinicError) as caught:
        staging.validate(w.authority(), batch.pk, stale)
    assert caught.value.code == ErrorCode.VERSION_CONFLICT


# --- source identities ------------------------------------------------------------------------


def test_source_ids_blank_and_repeated(import_world: ImportWorld) -> None:
    w = import_world
    batch = w.stage(
        "stock",
        [
            stock_row("SYN-R1", "20", code=w.tablets.sku),
            stock_row("", "5", code=w.amoxil_250.sku),
            stock_row("SYN-R1", "20", code=w.tablets.sku),
        ],
    )
    assert w.validate(batch) == {"valid": 1, "rejected": 1, "duplicate": 1}
    assert row(batch, 2).source_id == "(blank)"
    assert row(batch, 3).mapped["notes"] == "Repeats row 1 of this file; no effect."
    report = {line.row_number: line.state for line in staging.exception_report(batch)}
    assert report == {2: "rejected", 3: "duplicate"}


def test_mapping_without_a_source_id_uses_the_content_hash(import_world: ImportWorld) -> None:
    w = import_world
    no_id = w.mapping(
        "stock",
        columns={k: v for k, v in STOCK_COLUMNS.items() if k != "source_id"},
        code="SYN-NOID",
    )
    cells = {k: v for k, v in stock_row("SYN-R1", "20", code=w.tablets.sku).items() if k != "Ref"}
    batch = w.stage("stock", [cells], chosen=no_id)
    staged = row(batch, 1)
    assert staged.source_id.startswith("row:") and len(staged.source_id) == 44
    assert staged.source_key == f"SYN-NOID:{staged.source_id}"


def test_register_history_rows_stay_source_only(import_world: ImportWorld) -> None:
    w = import_world
    batch = w.stage(
        "history",
        [
            {
                "Ref": "SYN-H1",
                "Medicine": "SYN Paracetamol",
                "Date": "2026-10-01",
                "Entry": "SYN issued 10",
            }
        ],
    )
    assert w.validate(batch) == {"source_only": 1}
    assert staging.dry_run(batch)["rows"] == 1
    assert [line.state for line in staging.exception_report(batch)] == ["source_only"]


@pytest.mark.parametrize(
    ("target", "data"),
    [
        # Labels: SYN must be its own capitalised token.
        ("stock", {"Counted by": "Counter Nine"}),
        ("stock", {"Medicine": "Synthovel 50"}),
        ("stock", {"Medicine": "SYNTHOVEL 50"}),
        ("stock", {"Lot": "A2231"}),
        ("supplier", {"Statement": "Ledger page 4"}),
        ("supplier", {"Invoice": "INV 4"}),
        ("supplier", {"Supplier": "Kemar Traders"}),
        ("cash", {"Counted": "Counted by two"}),
        ("pay", {"Signed sheet": "Pay sheet"}),
        ("pay", {"Item": "Item four", "Basis": "detailed"}),
        ("history", {"Entry": "Zentrol 10 issued"}),
        ("history", {"Medicine": "Zentrol"}),
        # Source ids.
        ("stock", {"Ref": "R1"}),
        ("cash", {"Ref": "Till page 1"}),
        # Code columns: synthetic, or a value the application already holds.
        ("stock", {"Code": "Store item 4"}),
        ("stock", {"Place": "Main shelf"}),
        ("stock", {"Unit": "bottle"}),
        ("pay", {"Staff": "Dana Kerrow"}),
        # Number, date and choice columns hold no word of their own.
        ("stock", {"Qty": "twenty"}),
        ("stock", {"Expiry": "June 2027"}),
        ("stock", {"Cost": "free sample"}),
        ("supplier", {"Kind": "loan from Kemar"}),
        ("supplier", {"Amount": "ten pounds"}),
    ],
)
def test_non_synthetic_cells_are_refused_before_they_are_kept(
    import_world: ImportWorld, target: str, data: dict[str, str]
) -> None:
    """D10-05, G10-03: every mapped cell is checked before the file is stored; one that is not
    synthetic refuses the whole file. All names here are invented."""
    w = import_world
    base = {
        "stock": stock_row("SYN-R1", "20", code=w.tablets.sku),
        "supplier": supplier_row("SYN-S1", w.supplier_a.name, "10.00"),
        "cash": cash_row("SYN-C1", w.till.account.code, "1.00"),
        "pay": pay_row("SYN-P1", w.employee.staff_code, "3.00"),
        "history": {"Ref": "SYN-H1", "Medicine": "SYN Paracetamol", "Date": "2026-10-01",
                    "Entry": "SYN in 10"},
    }[target]  # fmt: skip
    with pytest.raises(ClinicError) as refused:
        w.stage(target, [base | data])
    assert "Nothing was kept" in refused.value.message
    assert not SourceFile.objects.exists() and not StagedBatch.objects.exists()
    # The same row with synthetic values is kept.
    w.stage(target, [base])


def test_an_unmapped_column_with_values_is_refused_before_it_is_kept(
    import_world: ImportWorld,
) -> None:
    """D10-05: a column the mapping does not name would be stored unread; it is refused."""
    w = import_world
    with pytest.raises(ClinicError) as refused:
        w.stage("cash", [cash_row("SYN-C1", w.till.account.code, "1.00") | {"Note": "x"}])
    assert "Note" in refused.value.message
    assert not SourceFile.objects.exists()
    # An unmapped column left empty holds nothing and is accepted.
    w.stage("cash", [cash_row("SYN-C1", w.till.account.code, "1.00") | {"Note": ""}])


def test_a_zero_cost_is_not_a_known_cost(import_world: ImportWorld) -> None:
    """D10-23: zero is refused; a blank cost stays unknown."""
    w = import_world
    batch = w.stage("stock", [stock_row("SYN-R1", "20", code=w.tablets.sku, cost="0")])
    assert w.validate(batch) == {"rejected": 1}
    assert "zero is not a known cost" in "; ".join(row(batch, 1).errors)


def test_a_source_id_repeated_with_other_values_is_rejected(import_world: ImportWorld) -> None:
    """A repeated id is a duplicate only when its values are the same (in the file, and against
    an imported row); a corrected value is an adjustment, never a re-import."""
    w = import_world
    batch = w.stage("stock", [
        stock_row("SYN-R1", "20", code=w.tablets.sku),
        stock_row("SYN-R1", "20", code=w.tablets.sku),
        stock_row("SYN-R1", "21", code=w.tablets.sku),
    ])  # fmt: skip
    w.validate(batch)
    assert [row(batch, n).state for n in (1, 2, 3)] == ["valid", "duplicate", "rejected"]
    assert "same source row id with other values" in row(batch, 3).errors[0]
    batch.refresh_from_db()
    staging.decide(w.authority(w.preparer), batch.pk, batch.version, row_number=3,
                   exclude_reason="SYN keep row 1")  # fmt: skip
    assert row(batch, 3).state == "excluded"
    batch.refresh_from_db()
    w.submit(batch)
    w.approve(batch, {"rows": 1, "unknown_cost_rows": 1, "quantities": {w.tablets.sku: "20"}})
    w.post(batch)
    again = w.stage("stock", [
        stock_row("SYN-R1", "20", code=w.tablets.sku),
        stock_row("SYN-R1", "25", code=w.tablets.sku, counted="SYN Recount"),
    ])  # fmt: skip
    w.validate(again)
    assert [row(again, n).state for n in (1, 2)] == ["duplicate", "rejected"]
    assert "imported as" in row(again, 2).errors[0]


def test_the_count_method_defaults_to_reported(import_world: ImportWorld) -> None:
    w = import_world
    batch = w.stage("stock", [stock_row("SYN-R1", "20", code=w.tablets.sku)])
    w.validate(batch)
    assert row(batch, 1).mapped["method"] == "reported_by"
