"""Regression tests for the S10 gate round 1 findings G10-01 to G10-17
(docs/tasks/s10-import/evidence/gate-round-1.md).

All data is synthetic (``SYN`` labels, invented names); expected figures are worked out by hand.
"""

from __future__ import annotations

import uuid
from datetime import date

import pytest
from django.db import DatabaseError, transaction

from clinic.catalogue.models import Item
from clinic.finance import cash
from clinic.finance import ledger as finance_ledger
from clinic.finance.models import CashAccount
from clinic.finance.tests.test_money_screens import signed_in
from clinic.identity.testing import Clock
from clinic.imports import cutover, openings, staging
from clinic.imports.models import CashOpening, SourceFile, StagedBatch
from clinic.imports.testing import (
    CUTOFF,
    REVIEWER_CAPABILITIES,
    ImportWorld,
    _account,
    cash_row,
    csv_bytes,
    make_person,
    stock_row,
    supplier_row,
)
from clinic.operations.reversal import reverse_document
from clinic.shared.errors import ClinicError, ErrorCode
from clinic.shared.money import Money

pytestmark = pytest.mark.django_db


def _submitted(w: ImportWorld, target: str, rows: list[dict[str, str]]) -> StagedBatch:
    batch = w.stage(target, rows)
    w.validate(batch)
    return w.submit(batch)


def _money(minor: int) -> Money:
    return Money(minor, finance_ledger.ledger_currency())


def _record_close(w: ImportWorld, account: CashAccount, minor: int) -> None:
    cash.record_cash_close(
        w.ctx(w.reviewer),
        key=uuid.uuid4(),
        cash_account_id=account.pk,
        cutoff_date=CUTOFF,
        counted=_money(minor),
        evidence="SYN count sheet",
    )


# --- G10-01: a cash opening is the account's first record --------------------------------------


def test_a_cash_close_before_the_opening_rejects_it_at_validation(w: ImportWorld) -> None:
    _record_close(w, w.till, 0)
    batch = w.stage("cash", [cash_row("SYN-C1", w.till.account.code, "250.00")])
    assert w.validate(batch) == {"rejected": 1}
    row = staging.rows_of(batch)[0]
    assert any("first record" in error for error in row.errors)


def test_a_cash_close_after_approval_refuses_the_posting(w: ImportWorld) -> None:
    batch = _submitted(w, "cash", [cash_row("SYN-C1", w.till.account.code, "250.00")])
    w.approve(batch, {"rows": 1, "amount_minor": 25000})
    _record_close(w, w.till, 0)
    with pytest.raises(ClinicError) as refused:
        w.post(batch)
    assert "nothing was posted" in refused.value.message
    assert not CashOpening.objects.exists()


def test_a_posting_dated_after_the_cutoff_still_rejects_the_opening(w: ImportWorld) -> None:
    """Any standing journal line on the account, whatever its date: money S07 already recorded
    would otherwise be counted twice."""
    batch = w.stage("cash", [cash_row("SYN-C1", w.till.account.code, "250.00")])
    receiver = make_person("syn-receiver-s10", ["money.receive"], w.at)
    _account(w.authority(w.setup), "unclassified_receipt_control")
    cash.receive_cash(
        w.ctx(receiver),
        key=uuid.uuid4(),
        cash_account_id=w.till.pk,
        amount=_money(500),
        received_date=date(2026, 11, 3),
    )
    assert w.validate(batch) == {"rejected": 1}
    assert any("first record" in e for e in staging.rows_of(batch)[0].errors)


# --- G10-03: the synthetic guard ----------------------------------------------------------------


def test_a_value_under_a_blank_header_is_refused_before_it_is_kept(w: ImportWorld) -> None:
    content = csv_bytes([stock_row("SYN-R1", "20", code=w.tablets.sku)])
    lines = content.decode().splitlines()
    # A trailing comma gives the header a blank last column; the data row fills it.
    changed = "\n".join([lines[0] + ",", lines[1] + ",Kemar Traders"]).encode()
    with pytest.raises(ClinicError) as refused:
        staging.stage(
            w.authority(),
            mapping_id=w.mapping("stock").pk,
            content=changed,
            name="SYN-blank.csv",
            cutoff_date=CUTOFF,
        )
    assert "column with no header" in refused.value.message
    assert not SourceFile.objects.exists()
    # An empty cell under the blank header is harmless.
    staging.stage(
        w.authority(),
        mapping_id=w.mapping("stock").pk,
        content="\n".join([lines[0] + ",", lines[1] + ","]).encode(),
        name="SYN-blank.csv",
        cutoff_date=CUTOFF,
    )


def test_screen_text_and_the_file_name_must_be_synthetic(w: ImportWorld) -> None:
    with pytest.raises(ClinicError) as named:
        w.stage("stock", [stock_row("SYN-R1", "20", code=w.tablets.sku)], name="march.csv")
    assert "file name must be synthetic" in named.value.message
    with pytest.raises(ClinicError) as described:
        staging.create_mapping(
            w.authority(),
            source_code="SYN-OTHER",
            target="supplier",
            columns=w.mapping("supplier").columns,
            date_format="YYYY-MM-DD",
            source_form="Ledger book kept by Dana Kerrow",
        )
    assert "source description must be synthetic" in described.value.message
    batch = w.stage("stock", [stock_row("SYN-R1", "x", code=w.tablets.sku)])
    w.validate(batch)
    batch.refresh_from_db()
    with pytest.raises(ClinicError) as excluded:
        staging.decide(
            w.authority(), batch.pk, batch.version, row_number=1, exclude_reason="Torn page"
        )
    assert "reason must be synthetic" in excluded.value.message
    batch.refresh_from_db()
    with pytest.raises(ClinicError) as abandoned:
        staging.abandon(w.authority(), batch.pk, batch.version, reason="Not needed")
    assert "reason must be synthetic" in abandoned.value.message
    with pytest.raises(ClinicError) as declared:
        cutover.declare_cutover(
            w.ctx(w.reviewer),
            key=uuid.uuid4(),
            group="stock",
            cutover_date=CUTOFF,
            superseded_sources="Stock register",
        )
    assert "list of registers must be synthetic" in declared.value.message


# --- G10-04 and G10-06: per part, per supplier, and the stock value -----------------------------


def test_the_sheet_reads_back_two_kinds_and_two_suppliers(w: ImportWorld) -> None:
    rows = [
        supplier_row("SYN-S1", w.supplier_a.name, "20.00", kind="advance"),
        supplier_row("SYN-S2", w.supplier_b.name, "5.00", kind="credit"),
    ]
    control = {
        "rows": 2,
        "amount_minor": 2500,
        "by_kind": {"advance": 2000, "credit": 500},
        "by_supplier": {w.supplier_a.name: 2000, w.supplier_b.name: 500},
    }
    batch = _submitted(w, "supplier", rows)
    # One supplier's figure missing: refused, though the total and the kinds agree.
    with pytest.raises(ClinicError):
        w.approve(batch, control | {"by_supplier": {w.supplier_a.name: 2500}})
    w.approve(batch, control)
    w.post(batch)
    sheet = cutover.reconciliation_sheet(w.authority(w.reviewer), batch.pk)
    assert sheet["posted"]["by_kind"] == {"advance": 2000, "credit": 500}
    assert sheet["posted"]["by_supplier"] == {w.supplier_a.name: 2000, w.supplier_b.name: 500}
    assert sheet["posted_differences"] == {}


def test_the_sheet_reads_back_two_accounts(w: ImportWorld) -> None:
    second = cash.open_cash_account(
        w.authority(w.setup), code="SYN-TILL-2", name="SYN Till two", kind="till"
    )
    control = {
        "rows": 2,
        "amount_minor": 27500,
        "by_account": {w.till.account.code: 25000, "SYN-TILL-2": 2500},
    }
    batch = w.run(
        "cash",
        [
            cash_row("SYN-C1", w.till.account.code, "250.00"),
            cash_row("SYN-C2", second.account.code, "25.00"),
        ],
        control,
    )
    sheet = cutover.reconciliation_sheet(w.authority(w.reviewer), batch.pk)
    assert sheet["posted"]["by_account"] == {w.till.account.code: 25000, "SYN-TILL-2": 2500}
    assert sheet["posted_differences"] == {}


def test_the_stock_value_and_unknown_cost_rows_are_signed_and_read_back(w: ImportWorld) -> None:
    rows = [
        # Two strips of ten at 12.50 a strip: 25.00; and 3 tablets at 0.333 each: 0.999, so
        # 1.00 in whole minor units (half up), never a rounded cost per tablet.
        stock_row("SYN-R1", "2", code=w.tablets.sku, unit="strip", cost="12.50"),
        stock_row("SYN-R2", "3", code=w.amoxil_250.sku, cost="0.333"),
        stock_row("SYN-R3", "4", code=w.amoxil_500.sku),
    ]
    batch = _submitted(w, "stock", rows)
    totals = staging.dry_run(batch)
    assert (totals["value_minor"], totals["unknown_cost_rows"]) == (2600, 1)
    quantities = {w.tablets.sku: "20", w.amoxil_250.sku: "3", w.amoxil_500.sku: "4"}
    with pytest.raises(ClinicError):
        w.approve(batch, {"rows": 3, "quantities": quantities, "unknown_cost_rows": 1})
    with pytest.raises(ClinicError):
        w.approve(batch, {"rows": 3, "quantities": quantities, "value_minor": 2600})
    w.approve(
        batch, {"rows": 3, "quantities": quantities, "value_minor": 2600, "unknown_cost_rows": 1}
    )
    w.post(batch)
    sheet = cutover.reconciliation_sheet(w.authority(w.reviewer), batch.pk)
    assert sheet["posted"]["value_minor"] == 2600
    assert sheet["posted"]["unknown_cost_rows"] == 1
    assert sheet["posted_differences"] == {}


# --- G10-05: blind control entry on the server --------------------------------------------------


@pytest.mark.parametrize("stage", ["staged", "validated", "submitted", "withdrawn"])
def test_a_second_person_sees_no_figure_before_approval(
    w: ImportWorld, password: str, frozen_clock: Clock, stage: str
) -> None:
    rows = [
        stock_row("SYN-R1", "20", code=w.tablets.sku),
        stock_row("SYN-R2", "x", code=w.amoxil_500.sku),
    ]
    batch = w.stage("stock", rows)
    if stage != "staged":
        w.validate(batch)
        _exclude(w, batch, 2)
    if stage in ("submitted", "withdrawn"):
        w.submit(batch)
    if stage == "withdrawn":
        batch.refresh_from_db()
        staging.withdraw(w.authority(), batch.pk, batch.version)
    reviewer = signed_in(w.reviewer, password, frozen_clock)
    address = f"/settings/import/{batch.pk}/"
    response = reviewer.get(address)
    assert response.status_code == 200
    html = response.content.decode()
    assert "Dry run hidden" in html
    assert "Rows that would post" not in html and w.tablets.sku not in html
    for state_word in ("Valid", "Rejected", "Excluded"):
        assert f"<dt>{state_word}</dt>" not in html
    assert f"{address}rows/1/" not in html
    assert reviewer.get(f"{address}rows/1/").status_code == 403


def _exclude(w: ImportWorld, batch: StagedBatch, number: int) -> None:
    batch.refresh_from_db()
    staging.decide(
        w.authority(), batch.pk, batch.version, row_number=number, exclude_reason="SYN illegible"
    )


# --- G10-07: the disclosure tolerates reversals of openings -------------------------------------


def test_a_reversed_cash_opening_is_disclosed_under_its_own_heading(
    w: ImportWorld, password: str, frozen_clock: Clock
) -> None:
    w.run("cash", [cash_row("SYN-C1", w.till.account.code, "250.00")],
          {"rows": 1, "amount_minor": 25000})  # fmt: skip
    opening = CashOpening.objects.get()
    reverse_document(
        w.ctx(w.reviewer), key=uuid.uuid4(), document_id=opening.document_id, reason="SYN error"
    )
    found = cutover.opening_control_disclosure()
    assert found == {
        openings.CASH_OPENING.code: -25000,
        f"{openings.CASH_OPENING.code} (reversal)": 25000,
    }
    html = signed_in(w.reviewer, password, frozen_clock).get("/settings/import/cutover/")
    assert f"{openings.CASH_OPENING.code} (reversal)" in html.content.decode()


# --- G10-08 and G10-09: who reads cash, and which codes stage -----------------------------------


def test_reading_a_cash_batch_needs_cash_close_or_finance_reports(w: ImportWorld) -> None:
    batch = w.stage("cash", [cash_row("SYN-C1", w.till.account.code, "250.00")])
    plain = make_person("syn-plain-s10", ["clinic.configure"], w.at)
    closer = make_person("syn-close-s10", ["clinic.configure", "cash.close"], w.at)
    reader = make_person("syn-report-s10", ["clinic.configure", "report.finance"], w.at)
    assert not staging.may_read(w.authority(plain), batch)
    assert staging.may_read(w.authority(closer), batch)
    assert staging.may_read(w.authority(reader), batch)
    with pytest.raises(ClinicError) as refused:
        w.stage("cash", [cash_row("SYN-C2", w.till.account.code, "1.00")], user=plain)
    assert "Choose one" in refused.value.message
    with pytest.raises(ClinicError) as forbidden:
        staging.create_mapping(
            w.authority(plain),
            source_code="SYN-CASH-2",
            target="cash",
            columns=w.mapping("cash").columns,
            date_format="YYYY-MM-DD",
            source_form="SYN cash book",
        )
    assert forbidden.value.code is ErrorCode.FORBIDDEN


@pytest.mark.parametrize("code", ["SYN-NO-SUCH-TILL", "inactive"])
def test_an_unknown_or_inactive_account_code_is_refused_at_staging(
    w: ImportWorld, code: str
) -> None:
    if code == "inactive":
        retired = cash.open_cash_account(
            w.authority(w.setup), code="SYN-OLD-TILL", name="SYN Old till", kind="till"
        )
        type(retired.account).objects.filter(pk=retired.account_id).update(is_active=False)
        code = "SYN-OLD-TILL"
    with pytest.raises(ClinicError) as refused:
        w.stage("cash", [cash_row("SYN-C1", code, "1.00")])
    assert refused.value.message == "Row 1: no active cash account has this code. Nothing was kept."
    assert not SourceFile.objects.exists()


# --- G10-10: filter before limiting; every blocking row listed ----------------------------------


def test_hidden_batches_do_not_crowd_out_visible_ones(w: ImportWorld) -> None:
    visible = w.stage("stock", [stock_row("SYN-R1", "20", code=w.tablets.sku)])
    for number in range(3):
        w.stage("cash", [cash_row(f"SYN-C{number}", w.salary.account.code, "1.00")])
    limited = make_person("syn-limited2-s10", ["clinic.configure", "catalogue.read"], w.at)
    assert staging.visible_batches(w.authority(limited), limit=1) == [visible]


def test_every_blocking_row_is_linked_and_r3_is_paged(
    w: ImportWorld, password: str, frozen_clock: Clock
) -> None:
    rows = [stock_row(f"SYN-R{n}", "x", code=w.tablets.sku) for n in range(1, 66)]
    batch = w.stage("stock", rows)
    w.validate(batch)
    preparer = signed_in(w.preparer, password, frozen_clock)
    address = f"/settings/import/{batch.pk}/"
    html = preparer.get(address).content.decode()
    assert "Showing rows 1 to 60 of 65." in html
    assert f'href="{address}rows/65/"' in html  # listed in R4 though not on R3's first page
    second = preparer.get(f"{address}?page=2").content.decode()
    assert "Showing rows 61 to 65 of 65." in second


# --- G10-11: the database keeps the approver apart from the preparer ----------------------------


def test_the_database_refuses_the_preparer_as_approver(w: ImportWorld) -> None:
    batch = _submitted(w, "stock", [stock_row("SYN-R1", "20", code=w.tablets.sku)])
    with pytest.raises(DatabaseError), transaction.atomic():
        StagedBatch.objects.filter(pk=batch.pk).update(approved_by=w.preparer)


# --- G10-12: facts validation relied on are checked again ---------------------------------------


def test_a_changed_lot_rule_refuses_the_approval(w: ImportWorld) -> None:
    batch = _submitted(w, "stock", [stock_row("SYN-R1", "20", code=w.tablets.sku)])
    Item.objects.filter(pk=w.tablets.pk).update(requires_batch=False)
    with pytest.raises(ClinicError) as refused:
        w.approve(batch, {"rows": 1, "unknown_cost_rows": 1, "quantities": {w.tablets.sku: "20"}})
    assert "lot or expiry rule" in refused.value.message


# --- G10-13: no hint of a hidden batch ----------------------------------------------------------


def test_a_duplicate_file_does_not_name_a_batch_its_stager_cannot_read(
    w: ImportWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [stock_row("SYN-R1", "20", code=w.tablets.sku)]
    w.stage("stock", rows, name="SYN-first.csv")
    with pytest.raises(ClinicError) as named:
        w.stage("stock", rows, name="SYN-first.csv")
    assert "SYN-first.csv" in named.value.message
    # Reading rules that hide the earlier batch (the services' own, made stricter here).
    monkeypatch.setattr(staging, "may_read", lambda authority, batch: False)
    with pytest.raises(ClinicError) as generic:
        w.stage("stock", rows, name="SYN-first.csv")
    assert generic.value.message == (
        "An identical file is already held; staging it again would change nothing."
    )


def test_a_cutover_refusal_does_not_reveal_a_hidden_open_batch(w: ImportWorld) -> None:
    w.run("cash", [cash_row("SYN-C1", w.till.account.code, "250.00")],
          {"rows": 1, "amount_minor": 25000})  # fmt: skip
    w.stage("cash", [cash_row("SYN-C2", w.salary.account.code, "1.00")])  # restricted, open
    declarer = make_person(
        "syn-declarer-s10", [c for c in REVIEWER_CAPABILITIES if c != "cash.full"], w.at
    )
    with pytest.raises(ClinicError) as refused:
        cutover.declare_cutover(
            w.ctx(declarer),
            key=uuid.uuid4(),
            group="cash",
            cutover_date=CUTOFF,
            superseded_sources="SYN cash book",
        )
    assert refused.value.message == (
        "This group cannot be cut over yet: an import of it is not finished."
    )


def test_the_source_ledger_hides_ordinary_rows_of_a_restricted_batch(w: ImportWorld) -> None:
    w.run(
        "cash",
        [
            cash_row("SYN-C1", w.till.account.code, "250.00"),
            cash_row("SYN-C2", w.salary.account.code, "900.00"),
        ],
        {"rows": 2, "amount_minor": 115000,
         "by_account": {w.till.account.code: 25000, w.salary.account.code: 90000}},
    )  # fmt: skip
    closer = make_person("syn-closer2-s10", ["clinic.configure", "cash.close"], w.at)
    assert cutover.source_ledger(w.authority(closer)) == []
    assert {e.source_id for e in cutover.source_ledger(w.authority(w.reviewer))} == {
        "SYN-C1",
        "SYN-C2",
    }


# --- G10-14: user-facing text, availability, abandon -------------------------------------------


def test_screens_show_no_internal_labels_and_offer_only_what_is_possible(
    w: ImportWorld, password: str, frozen_clock: Clock
) -> None:
    batch = _submitted(w, "stock", [stock_row("SYN-R1", "20", code=w.tablets.sku)])
    preparer = signed_in(w.preparer, password, frozen_clock)
    reviewer = signed_in(w.reviewer, password, frozen_clock)
    address = f"/settings/import/{batch.pk}/"
    for client, url in (
        (preparer, "/settings/import/"),
        (preparer, address),
        (preparer, "/settings/import/mappings/new/"),
        (reviewer, "/settings/import/cutover/"),
        (reviewer, f"{address}approve/"),
        (reviewer, "/settings/import/source-ledger/"),
    ):
        html = client.get(url).content.decode()
        assert "Q-11" not in html and "PROPOSED" not in html, url
    # G10-02: the cutover page says what is still open. Changed with the opening cutoff guards
    # (G10-20, D10-40): it said "Not yet guarded"; the guards are built, so it now names what is
    # guarded and what remains.
    page = reviewer.get("/settings/import/cutover/").content.decode()
    assert "Not yet guarded" not in page and "Still open:" in page
    # The preparer's next step on a submitted batch is a primary button.
    html = preparer.get(address).content.decode()
    assert '<button type="submit" name="action" value="withdraw">' in html
    # Abandoning is the preparer's. Changed with the opening cutoff guards (root gate round 2,
    # RS-1): a submitted or approved stock batch holds its medicines, so a second person who
    # may approve and post it may abandon it too; anyone else is refused the page.
    assert reviewer.get(f"{address}abandon/").status_code == 200
    assert preparer.get(f"{address}abandon/").status_code == 200
    # A reviewer without the posting capabilities sees Approve as unavailable, with why.
    weak = make_person("syn-weak-s10", ["clinic.configure", "catalogue.read"], w.at)
    weak_client = signed_in(weak, password, frozen_clock)
    html = weak_client.get(address).content.decode()
    assert "Unavailable: you do not hold every permission" in html
    assert weak_client.get(f"{address}abandon/").status_code == 403
    assert f'href="{address}approve/"' not in html


# --- G10-17: a history control sheet signs the source-only rows ---------------------------------


def test_a_history_control_signs_the_rows_kept_as_source_only(w: ImportWorld) -> None:
    rows = [
        {"Ref": "SYN-H1", "Medicine": "SYN Paracetamol", "Date": "2026-10-01",
         "Entry": "SYN in 10"},
        {"Ref": "SYN-H2", "Medicine": "SYN Paracetamol", "Date": "2026-10-02",
         "Entry": "SYN out 2"},
    ]  # fmt: skip
    batch = _submitted(w, "history", rows)
    with pytest.raises(ClinicError):
        w.approve(batch, {"rows": 0})
    w.approve(batch, {"rows": 2})


@pytest.fixture
def w(import_world: ImportWorld) -> ImportWorld:
    return import_world
