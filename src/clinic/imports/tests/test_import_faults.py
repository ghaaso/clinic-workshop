"""S10 fault injection (T13): a failure at any checkpoint an S10 command passes rolls the whole
command back (openings, counts, S06 openings, identities, the batch's stage), its key stays
free, and the same command then succeeds; a closed period refuses every S10 posting.

The checkpoints each command passes are found by running it once with a recording hook inside
a transaction that is then rolled back, so the list cannot drift from the code.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

import pytest
from django.db import transaction

from clinic.finance.models import JournalLine, Obligation, SupplierOpening
from clinic.imports import cutover, openings
from clinic.imports.models import (
    CashOpening,
    Cutover,
    PayOpening,
    SourceIdentity,
    StagedBatch,
    StockOpening,
)
from clinic.imports.testing import (
    CUTOFF,
    ImportWorld,
    cash_row,
    pay_row,
    stock_row,
    supplier_row,
)
from clinic.inventory.models import Batch, StockLayer, StockMovement
from clinic.operations import faults, periods
from clinic.operations.models import AuditEvent, DocumentCounter, OperationRecord, PostedDocument
from clinic.reconciliation.models import Count
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db

COUNTED = (
    PostedDocument,
    OperationRecord,
    DocumentCounter,
    StockMovement,
    StockLayer,
    Batch,
    Count,
    JournalLine,
    Obligation,
    SourceIdentity,
    StockOpening,
    CashOpening,
    PayOpening,
    Cutover,
)


def counts() -> dict[str, Any]:
    found: dict[str, Any] = {model.__name__: model.objects.count() for model in COUNTED}
    found["audit ok"] = AuditEvent.objects.filter(outcome="ok").count()
    found["posted S06 openings"] = SupplierOpening.objects.filter(status="posted").count()
    found["batches"] = sorted(StagedBatch.objects.values_list("stage", "status", "version"))
    return found


class Rollback(Exception):
    pass


def reached(command: Callable[[uuid.UUID], Any]) -> list[str]:
    names: list[str] = []
    try:
        with transaction.atomic(), faults.inject(names.append):
            command(uuid.uuid4())
            raise Rollback
    except Rollback:
        pass
    return names


def submitted(w: ImportWorld, target: str, rows: list[dict[str, str]]) -> StagedBatch:
    batch = w.stage(target, rows)
    w.validate(batch)
    return w.submit(batch)


def approved(
    w: ImportWorld, target: str, rows: list[dict[str, str]], control: dict[str, Any]
) -> StagedBatch:
    batch = submitted(w, target, rows)
    w.approve(batch, control)
    batch.refresh_from_db()
    return batch


def command_for(w: ImportWorld, name: str) -> Callable[[uuid.UUID], Any]:
    """One S10 command, ready to run once, with only the batches it needs."""
    if name == "approve":
        batch = submitted(
            w,
            "stock",
            [
                stock_row("SYN-R1", "2", code=w.tablets.sku, unit="strip", cost="12.50"),
                stock_row("SYN-R2", "5", code=w.amoxil_250.sku, lot="", expiry="", place="HOLD"),
            ],
        )
        control = {
            "rows": 2,
            "value_minor": 2500,
            "unknown_cost_rows": 1,
            "quantities": {w.tablets.sku: "20", w.amoxil_250.sku: "5"},
        }
        version = batch.version
        return lambda key: openings.approve(
            w.ctx(), key=key, batch_id=batch.pk, version=version, control=control
        )
    if name == "cutover":
        w.run(
            "supplier",
            [supplier_row("SYN-S9", w.supplier_b.name, "5.00")],
            {
                "rows": 1,
                "amount_minor": 500,
                "by_kind": {"payable": 500},
                "by_supplier": {w.supplier_b.name: 500},
            },
        )
        return lambda key: cutover.declare_cutover(
            w.ctx(),
            key=key,
            group="supplier",
            cutover_date=CUTOFF,
            superseded_sources="SYN purchase register",
        )
    target = name.removeprefix("post ")
    plans: dict[str, tuple[list[dict[str, str]], dict[str, Any]]] = {
        "stock": (
            [
                stock_row("SYN-X1", "7", code=w.amoxil_500.sku),
                stock_row("SYN-X2", "2", code=w.tablets.sku, unit="strip"),
            ],
            {
                "rows": 2,
                "unknown_cost_rows": 2,
                "quantities": {w.amoxil_500.sku: "7", w.tablets.sku: "20"},
            },
        ),
        "supplier": (
            [
                supplier_row("SYN-S1", w.supplier_a.name, "10.00"),
                supplier_row("SYN-S2", w.supplier_b.name, "4.00", kind="advance"),
            ],
            {
                "rows": 2,
                "amount_minor": 1400,
                "by_kind": {"advance": 400, "payable": 1000},
                "by_supplier": {w.supplier_a.name: 1000, w.supplier_b.name: 400},
            },
        ),
        "cash": (
            [
                cash_row("SYN-C1", w.till.account.code, "250.00"),
                cash_row("SYN-C2", w.salary.account.code, "900.00"),
            ],
            {
                "rows": 2,
                "amount_minor": 115000,
                "by_account": {w.till.account.code: 25000, w.salary.account.code: 90000},
            },
        ),
        "pay": (
            [pay_row("SYN-P1", w.employee.staff_code, "300.00")],
            {"rows": 1, "amount_minor": 30000},
        ),
        "history": (
            [{"Ref": "SYN-H1", "Medicine": "SYN", "Date": "2026-10-01", "Entry": "SYN in 10"}],
            {"rows": 1},
        ),
    }
    rows, wanted = plans[target]
    batch = approved(w, target, rows, wanted)
    version = batch.version
    # The version is fixed when the command is built, so a replay sends the same payload.
    return lambda key: openings.post(w.ctx(), key=key, batch_id=batch.pk, version=version)


NAMES = (
    "approve",
    "post stock",
    "post supplier",
    "post cash",
    "post pay",
    "post history",
    "cutover",
)
EXPECTED = {
    "approve": "imports.after_approval",
    "post stock": "imports.after_opening_count",
    "post cash": "imports.after_cash_opening",
    "post pay": "imports.after_pay_opening",
    "post history": "imports.after_batch_post",
    "cutover": "imports.after_cutover",
}


@pytest.mark.parametrize("name", NAMES)
def test_a_fault_at_any_checkpoint_of_an_s10_command_leaves_no_trace(
    name: str, import_world: ImportWorld
) -> None:
    command = command_for(import_world, name)
    checkpoints = reached(command)
    assert checkpoints, "the command passes at least one checkpoint"
    if name in EXPECTED:
        assert EXPECTED[name] in checkpoints
    before = counts()
    for checkpoint in sorted(set(checkpoints)):
        key = uuid.uuid4()
        with pytest.raises(faults.InjectedFault), faults.inject(faults.fail_at(checkpoint)):
            command(key)
        assert counts() == before, checkpoint
        assert not OperationRecord.objects.filter(pk=key).exists(), checkpoint
    final = uuid.uuid4()
    outcome = command(final)
    assert OperationRecord.objects.filter(pk=final).exists()
    assert outcome.document_number
    # The same key replays the first outcome; nothing is posted twice.
    after = counts()
    again = command(final)
    assert again.replayed and counts() == after


def test_a_closed_period_refuses_every_s10_posting(import_world: ImportWorld) -> None:
    w = import_world
    names = {
        name: command_for(w, name)
        for name in ("post stock", "post supplier", "post cash", "post pay")
    }
    periods.close_period(w.authority(w.reviewer), through=CUTOFF, reason="SYN month end")
    before = counts()
    for name, command in names.items():
        with pytest.raises(ClinicError) as caught:
            command(uuid.uuid4())
        assert caught.value.code is ErrorCode.PERIOD_CLOSED, name
        assert counts() == before, name
