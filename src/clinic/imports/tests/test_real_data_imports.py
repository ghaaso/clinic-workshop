"""Opening imports with the owner's real-data authorization (D10-05 as amended, D11-18).

Off (the default, and every other S10 test): a real-looking file, mapping or text is refused
before anything is kept, by the service and, for the source code, by the database. On (the
opening-imports scope only): the synthetic-only guard is not applied, and every other S10 rule
still is. Revoked: new real files are refused again, and a batch staged while it was on is held
as it is, with nothing deleted or hidden.

The "real-looking" values are invented for these tests and carry no SYN token on purpose:
"opening-stock.csv", "STOCK-SHEET", "LOT-EXAMPLE", "Example Counter", "Pharmacy Shelf",
"Example Staff One". None of them is clinic data. The tests that turn the scope on commit
(``committed_db``); the fixture removes what they add.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from django.conf import settings
from django.db import IntegrityError, connection, connections, transaction
from django.db.migrations.executor import MigrationExecutor

from clinic.identity.testing import Clock
from clinic.imports import cutover, forms, staging, views
from clinic.imports.models import ColumnMapping, SourceFile, StagedBatch, StagedRow
from clinic.imports.testing import (
    CUTOFF,
    STOCK_COLUMNS,
    ImportWorld,
    build_import_world,
    csv_bytes,
    pay_row,
    stock_row,
)
from clinic.operations import realdata
from clinic.operations.testing import authorize_real_data, random_tag
from clinic.people import staff
from clinic.shared.errors import ClinicError, ErrorCode

REAL_LABEL = "Example Staff One"  # invented
SHELF = "Pharmacy Shelf"  # an invented header outside mapping.HEADER_WORDS
REAL_COLUMNS = {**STOCK_COLUMNS, "location": SHELF}
APP, BEFORE, AFTER = (
    "clinic_imports",
    "0008_stock_cutoff_day",
    "0009_source_code_synthetic_unless_authorized",
)


def _real_rows(w: ImportWorld) -> list[dict[str, str]]:
    """One invented, real-looking stock row: two strips of ten at 12.50 a strip."""
    row = stock_row(
        "R1", "2", code=w.tablets.sku, unit="strip", cost="12.50", lot="LOT-EXAMPLE",
        counted="Example Counter",
    )  # fmt: skip
    row[SHELF] = row.pop("Place")
    return [row]


def _control(w: ImportWorld) -> dict[str, object]:
    return {
        "rows": 1,
        "value_minor": 2500,
        "unknown_cost_rows": 0,
        "quantities": {w.tablets.sku: "20"},
    }


def _real_mapping(w: ImportWorld) -> ColumnMapping:
    return staging.create_mapping(
        w.authority(),
        source_code="STOCK-SHEET",
        target="stock",
        columns=REAL_COLUMNS,
        date_format="YYYY-MM-DD",
        source_form="Stock sheet kept at the pharmacy (invented)",
    )


def _stage(
    w: ImportWorld, chosen: ColumnMapping, rows: list[dict[str, str]], name: str
) -> StagedBatch:
    return staging.stage(
        w.authority(), mapping_id=chosen.pk, content=csv_bytes(rows), name=name, cutoff_date=CUTOFF
    )


def _insert_mapping(w: ImportWorld, code: str) -> None:
    """A raw insert of a mapping by the runtime role (the web's database user)."""
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO clinic_imports_columnmapping (id, source_code, version, target, columns, "
            "date_format, source_form, created_by_id, created_at) "
            "VALUES (%s, %s, 1, 'stock', '{}'::jsonb, 'YYYY-MM-DD', 'invented', %s, now())",
            [uuid.uuid4(), code, w.preparer.pk],
        )


# --- off: exactly as before -------------------------------------------------------------------


@pytest.mark.django_db
def test_off_a_real_looking_file_mapping_and_code_are_refused_before_anything_is_kept(
    import_world: ImportWorld,
) -> None:
    w = import_world
    assert staging.synthetic_only()
    with pytest.raises(ClinicError, match="starts with SYN-"):
        _real_mapping(w)
    with pytest.raises(ClinicError, match="must be synthetic"):
        staging.create_mapping(
            w.authority(), source_code="SYN-OTHER", target="stock", columns=REAL_COLUMNS,
            date_format="YYYY-MM-DD", source_form="SYN stock sheet",
        )  # fmt: skip
    with pytest.raises(ClinicError) as refused:
        w.stage("stock", [stock_row("R1", "2", code=w.tablets.sku, lot="LOT-EXAMPLE")])
    assert "Nothing was kept" in refused.value.message
    with pytest.raises(ClinicError, match="file name must be synthetic"):
        w.stage("stock", [stock_row("SYN-R1", "2", code=w.tablets.sku)], name="opening-stock.csv")
    assert not SourceFile.objects.exists() and not StagedBatch.objects.exists()
    assert not ColumnMapping.objects.filter(source_code__in=["STOCK-SHEET", "SYN-OTHER"]).exists()
    # The database refuses the code too, for the runtime role.
    with pytest.raises(IntegrityError, match="starts with SYN- until the owner authorizes"):
        _insert_mapping(w, "STOCK-SHEET")


@pytest.mark.django_db
def test_off_the_screens_say_synthetic_only() -> None:
    assert views.rule_text() == views.SYNTHETIC
    assert "Synthetic SYN- samples only" in str(forms.StageForm().fields["file"].help_text)
    assert str(forms.MappingForm().fields["source_code"].help_text).startswith("SYN- and")


# --- on: the guard is not applied, every other rule is ---------------------------------------


@pytest.fixture
def real_imports(committed_db: None, frozen_clock: Clock) -> ImportWorld:
    world = build_import_world(frozen_clock.now())
    authorize_real_data(realdata.OPENING_IMPORTS)
    return world


def test_on_a_real_looking_file_posts_under_every_other_rule(real_imports: ImportWorld) -> None:
    w = real_imports
    assert not staging.synthetic_only()
    assert views.rule_text().startswith("Real opening files are authorized (Example Owner, ")
    assert str(forms.StageForm().fields["file"].help_text).startswith("Real opening files are")
    assert "SYN" not in str(forms.MappingForm().fields["source_code"].help_text)
    chosen = _real_mapping(w)
    rows = _real_rows(w)
    # Every other rule still applies: a column outside the mapping, a future cutoff.
    with pytest.raises(ClinicError, match="not in the mapping but hold values"):
        _stage(w, chosen, [rows[0] | {"Note": "Example note"}], "opening-stock.csv")
    with pytest.raises(ClinicError, match="cannot be in the future"):
        staging.stage(
            w.authority(), mapping_id=chosen.pk, content=csv_bytes(rows), name="opening-stock.csv",
            cutoff_date=w.at.date() + timedelta(days=1),
        )  # fmt: skip
    assert not SourceFile.objects.exists()
    batch = _stage(w, chosen, rows, "opening-stock.csv")
    assert w.validate(batch) == {"valid": 1}
    staged = StagedRow.objects.get(batch_id=batch.pk)
    assert staged.mapped["counted_by"] == "Example Counter" and staged.errors == []
    w.submit(batch)
    # Two persons: the preparer does not approve; the blind control sheet must match.
    with pytest.raises(ClinicError) as own:
        w.approve(batch, _control(w), user=w.preparer)
    assert own.value.code is ErrorCode.FORBIDDEN
    with pytest.raises(ClinicError):
        w.approve(batch, {**_control(w), "value_minor": 2400})
    w.approve(batch, _control(w))
    w.post(batch)
    batch.refresh_from_db()
    assert batch.status == "posted"
    # The cutover's list of registers may be real too.
    cutover.declare_cutover(
        w.ctx(w.reviewer), key=uuid.uuid4(), group="stock", cutover_date=CUTOFF,
        superseded_sources="Stock register",
    )  # fmt: skip
    # Real exclusion reasons and cutover registers are accepted too; the staff scope is closed.
    with pytest.raises(ClinicError, match="Only synthetic staff records"):
        staff.create_employee(
            w.authority(w.setup), staff_code="EXAMPLE-A", label="Example Staff One"
        )
    assert staff.synthetic_only()


def test_on_typed_texts_need_no_syn_token(real_imports: ImportWorld) -> None:
    w = real_imports
    batch = _stage(w, _real_mapping(w), [_real_rows(w)[0] | {"Qty": "x"}], "opening-stock.csv")
    w.validate(batch)
    batch.refresh_from_db()
    staging.decide(w.authority(), batch.pk, batch.version, row_number=1, exclude_reason="Torn page")
    batch.refresh_from_db()
    staging.abandon(w.authority(), batch.pk, batch.version, reason="Not needed")
    batch.refresh_from_db()
    assert batch.status == "abandoned"


def test_revoking_refuses_new_real_files_and_holds_staged_ones_deleting_nothing(
    real_imports: ImportWorld,
) -> None:
    w = real_imports
    chosen = _real_mapping(w)
    staged = _stage(w, chosen, _real_rows(w), "opening-stock.csv")
    submitted = _stage(w, chosen, [_real_rows(w)[0] | {"Ref": "R2"}], "opening-stock-2.csv")
    w.validate(submitted)
    w.submit(submitted)
    files, rows = SourceFile.objects.count(), StagedRow.objects.count()
    authorize_real_data(realdata.OPENING_IMPORTS, on=False)
    assert staging.synthetic_only()
    assert views.rule_text() == views.SYNTHETIC
    with pytest.raises(ClinicError, match=r"Nothing was kept|file name must be synthetic"):
        _stage(w, chosen, [_real_rows(w)[0] | {"Ref": "R3"}], "opening-stock-3.csv")
    with pytest.raises(ClinicError, match="starts with SYN-"):
        _real_mapping(w)
    for step in (lambda: w.validate(staged), lambda: w.submit(staged),
                 lambda: w.approve(submitted, _control(w)), lambda: w.post(submitted)):  # fmt: skip
        with pytest.raises(ClinicError) as held:
            step()
        assert held.value.code is ErrorCode.FORBIDDEN
        assert held.value.message == staging.HELD
    # Nothing was deleted or hidden: the files, rows and the real mapping stay and are listed.
    assert (SourceFile.objects.count(), StagedRow.objects.count()) == (files, rows)
    assert chosen.pk in {m.pk for m in staging.latest_mappings(w.authority())}
    assert staging.holds_real_data(StagedBatch.objects.get(pk=staged.pk))
    # A held batch may still be withdrawn and abandoned (with a synthetic reason while off).
    submitted.refresh_from_db()
    staging.withdraw(w.authority(), submitted.pk, submitted.version)
    submitted.refresh_from_db()
    staging.abandon(w.authority(), submitted.pk, submitted.version, reason="SYN revoked")
    # Authorized again, the held batch goes on.
    authorize_real_data(realdata.OPENING_IMPORTS)
    assert w.validate(staged) == {"valid": 1}


def test_a_synthetic_batch_is_never_held(real_imports: ImportWorld) -> None:
    w = real_imports
    batch = w.stage("stock", [stock_row("SYN-R1", "2", code=w.tablets.sku, unit="strip")])
    authorize_real_data(realdata.OPENING_IMPORTS, on=False)
    assert not staging.holds_real_data(batch)
    w.validate(batch)


def test_on_the_runtime_role_may_insert_a_real_source_code(real_imports: ImportWorld) -> None:
    _insert_mapping(real_imports, "STOCK-RAW")
    assert ColumnMapping.objects.filter(source_code="STOCK-RAW").exists()
    # The shape is still required with the scope on.
    with pytest.raises(IntegrityError, match="imports_mapping_source_shape"):
        _insert_mapping(real_imports, "stock raw")


def test_the_migration_reverses_and_applies_again(committed_db: None, frozen_clock: Clock) -> None:
    """Back to 0008 restores the check constraint (no real code exists, so it applies); forward
    to 0009 restores the trigger. With a real code stored, going back fails and changes nothing."""
    w = build_import_world(frozen_clock.now())
    migrator = connections[settings.MIGRATION_DATABASE_ALIAS]
    try:
        MigrationExecutor(migrator).migrate([(APP, BEFORE)])
        with pytest.raises(IntegrityError, match="imports_mapping_source_synthetic"):
            _insert_mapping(w, "STOCK-SHEET")
    finally:
        # the app's latest migration (AFTER today), so a later migration is never left reversed
        latest = MigrationExecutor(migrator)
        latest.migrate(latest.loader.graph.leaf_nodes(APP))
    with pytest.raises(IntegrityError, match="starts with SYN- until the owner authorizes"):
        _insert_mapping(w, "STOCK-SHEET")
    authorize_real_data(realdata.OPENING_IMPORTS)
    _insert_mapping(w, "STOCK-SHEET")
    with pytest.raises(IntegrityError):
        MigrationExecutor(migrator).migrate([(APP, BEFORE)])
    assert (APP, AFTER) in MigrationExecutor(migrator).loader.applied_migrations


# --- after the refute review (P2-1 to P2-4) ---------------------------------------------------


def _synthetic_named(w: ImportWorld, chosen: ColumnMapping, row: dict[str, str]) -> StagedBatch:
    return _stage(w, chosen, [row], f"SYN-{random_tag()}.csv")


def test_after_a_revoke_a_mapping_made_while_on_is_not_used_and_its_batches_are_held(
    real_imports: ImportWorld,
) -> None:
    """P2-1: a real code and description, plain header words, synthetic rows and file name."""
    w = real_imports
    plain = staging.create_mapping(
        w.authority(), source_code="STOCK-PLAIN", target="stock", columns=STOCK_COLUMNS,
        date_format="YYYY-MM-DD", source_form="Stock sheet kept at the pharmacy (invented)",
    )  # fmt: skip
    synthetic_row = stock_row("SYN-R1", "2", code=w.tablets.sku, unit="strip")
    before = _synthetic_named(w, plain, synthetic_row)
    authorize_real_data(realdata.OPENING_IMPORTS, on=False)
    with pytest.raises(ClinicError, match="mapping was made while real opening files"):
        _synthetic_named(w, plain, synthetic_row | {"Ref": "SYN-R2"})
    assert staging.holds_real_data(before)
    with pytest.raises(ClinicError, match="holds real data"):
        w.validate(before)


def test_after_a_revoke_real_cell_content_under_a_synthetic_name_is_held(
    real_imports: ImportWorld,
) -> None:
    """P2-4: the content branch alone (synthetic mapping and file name)."""
    w = real_imports
    row = stock_row("SYN-R1", "2", code=w.tablets.sku, unit="strip", counted="Example Counter")
    batch = _synthetic_named(w, w.mapping("stock"), row)
    authorize_real_data(realdata.OPENING_IMPORTS, on=False)
    assert staging.holds_real_data(batch)
    with pytest.raises(ClinicError, match="holds real data"):
        w.validate(batch)


def test_after_a_revoke_a_reason_typed_while_on_holds_the_batch(real_imports: ImportWorld) -> None:
    """P2-3: a synthetic file whose row was excluded with a real reason while on."""
    w = real_imports
    batch = _synthetic_named(w, w.mapping("stock"), stock_row("SYN-R1", "x", code=w.tablets.sku))
    w.validate(batch)
    batch.refresh_from_db()
    staging.decide(w.authority(), batch.pk, batch.version, row_number=1, exclude_reason="Torn page")
    authorize_real_data(realdata.OPENING_IMPORTS, on=False)
    assert staging.holds_real_data(StagedBatch.objects.get(pk=batch.pk))


def test_a_real_staff_record_does_not_open_pay_opening_files(
    committed_db: None, frozen_clock: Clock
) -> None:
    """P2-2: with only the staff scope on, a pay file naming a real staff code is refused before
    anything is kept, although the code is one the application holds."""
    w = build_import_world(frozen_clock.now())
    authorize_real_data(realdata.STAFF_RECORDS)
    staff.create_employee(w.authority(w.setup), staff_code="EXAMPLE-A", label=REAL_LABEL)
    with pytest.raises(ClinicError, match="neither synthetic"):
        w.stage("pay", [pay_row("SYN-P1", "EXAMPLE-A", "3.00")])
    assert not StagedBatch.objects.filter(target="pay").exists()
    w.stage("pay", [pay_row("SYN-P1", w.employee.staff_code, "3.00")])


def test_with_opening_imports_on_the_staff_trigger_still_refuses(real_imports: ImportWorld) -> None:
    with pytest.raises(IntegrityError, match="needs a code starting SYN-"):
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO clinic_people_employee (id, staff_code, label, created_at, "
                "created_by_id) VALUES (%s, 'EXAMPLE-A', %s, now(), %s)",
                [uuid.uuid4(), REAL_LABEL, real_imports.setup.pk],
            )


def test_a_syn_mapping_entered_on_the_screen_while_on_stays_synthetic(
    real_imports: ImportWorld, password: str, frozen_clock: Clock
) -> None:
    """Second review P2: the screen's own description followed the scope, not the code, so a
    SYN mapping entered while on was held and refused after a revoke."""
    from clinic.finance.tests.test_money_screens import signed_in

    w = real_imports
    preparer = signed_in(w.preparer, password, frozen_clock)
    response = preparer.post(
        "/settings/import/mappings/new/",
        {"source_code": "SYN-CASH-SCREEN", "target": "cash", "date_format": "DD/MM/YYYY",
         "columns": "source_id = Ref\naccount = Acct\namount = Balance\nevidence = Counted"},
    )  # fmt: skip
    assert response.status_code == 302
    authorize_real_data(realdata.OPENING_IMPORTS, on=False)
    assert staging._synthetic_mapping(ColumnMapping.objects.get(source_code="SYN-CASH-SCREEN"))
