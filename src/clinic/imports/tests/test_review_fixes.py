"""Regression tests for the S10 refute-review findings (docs/tasks/s10-import/evidence/).

P1-1 an approved batch that can no longer post is abandoned and stops blocking the cutover;
P1-3 a stock unit changed after validation refuses approval and posting; P2-6 a total that
hides two offsetting errors is refused; P2-8 nobody approves their own pay opening; P2-9 S02's
parent rows of a submitted batch do not change at the database level; P3 a malformed control
figure is a plain refusal, not a server error. Synthetic data only; expected values by hand.
"""

from __future__ import annotations

import uuid

import pytest
from django.db import DatabaseError, connection, transaction

from clinic.catalogue import services as catalogue
from clinic.identity.permissions import Authority
from clinic.imports import cutover, openings, staging
from clinic.imports.models import Cutover, StagedBatch
from clinic.imports.testing import (
    CUTOFF,
    ImportWorld,
    cash_row,
    make_person,
    pay_row,
    stock_row,
    supplier_row,
)
from clinic.inventory.models import StockMovement
from clinic.people import staff
from clinic.people.models import Employee
from clinic.shared.errors import ClinicError, ErrorCode

DISAGREE = (
    "The control sheet's figures and the file disagree; nothing was approved. "
    "Check every figure against the approved control sheet."
)

pytestmark = pytest.mark.django_db


def _submitted(w: ImportWorld, target: str, rows: list[dict[str, str]]) -> StagedBatch:
    batch = w.stage(target, rows)
    w.validate(batch)
    return w.submit(batch)


def test_an_approved_batch_that_cannot_post_is_abandoned_and_unblocks_cutover(
    import_world: ImportWorld,
) -> None:
    w = import_world
    control = {"rows": 1, "unknown_cost_rows": 1, "quantities": {w.tablets.sku: "20"}}
    stuck = _submitted(w, "stock", [stock_row("SYN-R1", "20", code=w.tablets.sku)])
    w.approve(stuck, control)
    # Another file opens the same medicine first: the approved batch can no longer post.
    w.run("stock", [stock_row("SYN-R9", "20", code=w.tablets.sku)], control)
    with pytest.raises(ClinicError) as refused:
        w.post(stuck)
    assert refused.value.code is ErrorCode.INVALID_VALUE
    with pytest.raises(ClinicError) as blocked:
        cutover.declare_cutover(
            w.ctx(w.reviewer), key=uuid.uuid4(), group="stock", cutover_date=CUTOFF,
            superseded_sources="SYN stock register",
        )  # fmt: skip
    assert blocked.value.code is ErrorCode.INVALID_VALUE
    stuck.refresh_from_db()
    from clinic.imports import staging

    with pytest.raises(ClinicError):
        staging.abandon(w.authority(w.preparer), stuck.pk, stuck.version, reason="  ")
    staging.abandon(w.authority(w.preparer), stuck.pk, stuck.version, reason="SYN opened twice")
    stuck.refresh_from_db()
    assert (stuck.status, stuck.stage) == ("abandoned", "approved")
    assert stuck.approval_document is not None  # the signed approval stays as history
    cutover.declare_cutover(
        w.ctx(w.reviewer), key=uuid.uuid4(), group="stock", cutover_date=CUTOFF,
        superseded_sources="SYN stock register",
    )  # fmt: skip
    assert Cutover.objects.filter(group="stock").exists()
    assert StockMovement.objects.filter(batch__item=w.tablets).count() == 1


def test_a_stock_unit_changed_after_validation_refuses_approval(import_world: ImportWorld) -> None:
    w = import_world
    batch = _submitted(w, "stock", [stock_row("SYN-R1", "20", code=w.amoxil_250.sku)])
    item = w.amoxil_250
    item.refresh_from_db()
    catalogue.update_item_units(
        Authority(w.reviewer, mfa_verified=True, at=w.at), item, base_unit="capsule",
        quantum="1", expected_version=item.version,
    )  # fmt: skip
    with pytest.raises(ClinicError) as refused:
        w.approve(
            batch, {"rows": 1, "unknown_cost_rows": 1, "quantities": {w.amoxil_250.sku: "20"}}
        )
    assert "stock unit or pack changed" in refused.value.message
    assert not StockMovement.objects.exists()


@pytest.mark.parametrize(
    ("target", "rows", "control", "part"),
    [
        (
            "supplier",
            "two_kinds",
            {"rows": 2, "amount_minor": 2500, "by_kind": {"advance": 1500, "credit": 1000}},
            "kind advance",
        ),
        (
            "supplier",
            "two_kinds",
            {"rows": 2, "amount_minor": 2500},
            "kind advance",
        ),
        (
            "cash",
            "two_accounts",
            {"rows": 2, "amount_minor": 115000},
            "account",
        ),
    ],
)
def test_a_total_hiding_offsetting_errors_is_refused(
    import_world: ImportWorld, target: str, rows: str, control: dict[str, object], part: str
) -> None:
    """D10-27: with two kinds or accounts the control sheet gives each, and each must agree."""
    w = import_world
    files = {
        "two_kinds": [
            supplier_row("SYN-S1", w.supplier_a.name, "20.00", kind="advance"),
            supplier_row("SYN-S2", w.supplier_b.name, "5.00", kind="credit"),
        ],
        "two_accounts": [
            cash_row("SYN-C1", w.till.account.code, "250.00"),
            cash_row("SYN-C2", w.salary.account.code, "900.00"),
        ],
    }
    batch = _submitted(w, target, files[rows])
    with pytest.raises(ClinicError) as refused:
        w.approve(batch, control)
    assert refused.value.code is ErrorCode.INVALID_VALUE
    # G10-05: the refusal names no figure, so the reviewer cannot learn the file's.
    assert refused.value.message == DISAGREE
    assert any(part in name for name in openings._differences(control, staging.dry_run(batch)))
    batch.refresh_from_db()
    assert batch.stage == "submitted"


def test_nobody_approves_their_own_pay_opening(import_world: ImportWorld) -> None:
    w = import_world
    mine = staff.create_employee(
        Authority(w.setup, mfa_verified=True, at=w.at), staff_code="SYN-EMP-R", label="SYN Rev",
        person_id=w.reviewer.pk,
    )  # fmt: skip
    batch = _submitted(w, "pay", [pay_row("SYN-P1", mine.staff_code, "300.00")])
    with pytest.raises(ClinicError) as refused:
        w.approve(batch, {"rows": 1, "amount_minor": 30000})
    assert refused.value.code is ErrorCode.FORBIDDEN
    assert "your own pay record" in refused.value.message
    w.approve(batch, {"rows": 1, "amount_minor": 30000}, user=w.second_reviewer)
    assert Employee.objects.filter(pk=mine.pk).exists()


def test_parent_rows_of_a_submitted_batch_do_not_change(import_world: ImportWorld) -> None:
    """D10-29: S02's parent rows are guarded too, not only S10's child rows."""
    w = import_world
    batch = _submitted(w, "cash", [cash_row("SYN-C1", w.till.account.code, "250.00")])
    ident = str(batch.pk)
    statements: tuple[tuple[str, list[str]], ...] = (
        ("UPDATE clinic_operations_importbatch SET source_sha256 = %s WHERE id = %s",
         ["0" * 64, ident]),
        ("UPDATE clinic_operations_importbatch SET mapping_version = %s WHERE id = %s",
         ["SYN-OTHER v9", ident]),
        ("UPDATE clinic_operations_importrow SET data = %s WHERE batch_id = %s",
         ['{"Amount": "999.00"}', ident]),
        ("UPDATE clinic_operations_importrow SET valid = false WHERE batch_id = %s", [ident]),
        ("UPDATE clinic_imports_stagedbatch SET restricted_rows = true "
         "WHERE importbatch_ptr_id = %s", [ident]),
    )  # fmt: skip
    for statement, params in statements:
        with pytest.raises(DatabaseError), transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(statement, params)


def test_a_malformed_control_figure_is_a_plain_refusal(import_world: ImportWorld) -> None:
    w = import_world
    batch = _submitted(w, "stock", [stock_row("SYN-R1", "20", code=w.tablets.sku)])
    for control in (
        {"rows": 1, "unknown_cost_rows": 1, "quantities": {w.tablets.sku: "twenty"}},
        {"rows": "one", "quantities": {w.tablets.sku: "20"}},
    ):
        with pytest.raises(ClinicError) as refused:
            w.approve(batch, control)
        assert refused.value.code is ErrorCode.INVALID_VALUE


def test_a_salary_batch_is_hidden_from_a_reader_without_cash_full(
    import_world: ImportWorld,
) -> None:
    """P1-2: restricted from staging on, before validation sets any row's flag."""
    w = import_world
    batch = w.stage("cash", [cash_row("SYN-C2", w.salary.account.code, "900.00")])
    reader = make_person("syn-reader-s10", ["clinic.configure", "money.pay"], w.at)
    with pytest.raises(ClinicError) as hidden:
        openings.post(w.ctx(reader), key=uuid.uuid4(), batch_id=batch.pk, version=batch.version)
    assert hidden.value.code is ErrorCode.FORBIDDEN
