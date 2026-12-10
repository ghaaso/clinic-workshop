"""S06 fault injection and closed periods (T13 as far as S06 goes).

A failure at any checkpoint an S06 command passes rolls the whole command back, its key stays
free, and the same command then posts normally. Every S06 posting command is refused on a
closed posting date. The checkpoints each command passes are found by running it once with a
recording hook inside a transaction that is then rolled back, so the list cannot drift from the
code (the S07 pattern).
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import date, timedelta
from typing import Any

import pytest
from django.db import transaction

from clinic.finance import supplier_money, supplier_returns, suppliers
from clinic.finance.models import (
    Allocation,
    CostRevision,
    InvoiceMatch,
    Journal,
    JournalLine,
    Obligation,
    Payment,
    ReturnSettlementLink,
    Settlement,
    SettlementApplication,
    SupplierCredit,
    SupplierInvoice,
    SupplierOpening,
    SupplierRefund,
)
from clinic.finance.supplier_testing import SupplierWorld
from clinic.identity.permissions import Authority
from clinic.inventory.models import LayerAllocation, StockLayer, StockMovement
from clinic.operations import faults, periods
from clinic.operations.models import AuditEvent, DocumentCounter, OperationRecord, PostedDocument
from clinic.operations.reversal import reverse_document
from clinic.operations.testing import lcu
from clinic.purchasing import returns
from clinic.purchasing.models import SupplierReturn, SupplierReturnLine
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db

COUNTED = (
    PostedDocument, Journal, JournalLine, Obligation, Settlement, Allocation, Payment,
    InvoiceMatch, CostRevision, SupplierCredit, SettlementApplication, SupplierRefund,
    SupplierReturn, SupplierReturnLine, ReturnSettlementLink, StockMovement, StockLayer,
    LayerAllocation, OperationRecord, DocumentCounter,
)  # fmt: skip


def counts() -> dict[str, int]:
    found = {model.__name__: model.objects.count() for model in COUNTED}
    found["posted invoices"] = SupplierInvoice.objects.filter(status="posted").count()
    found["posted openings"] = SupplierOpening.objects.filter(status="posted").count()
    found["audit ok"] = AuditEvent.objects.filter(outcome="ok").count()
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


Command = Callable[..., Any]


def prepared(world: SupplierWorld) -> dict[str, Command]:
    """Every S06 posting command, and the generic reversal of a supplier payment and of a
    supplier refund (root gate G06-18), ready to run once against one prepared supplier. Each
    takes the operation key and, optionally, the context to run as (the closed-period test runs
    them a day later)."""
    world.fund(10_000)
    billed = world.receive("10", delivery_date=date(2026, 10, 1))
    unbilled = world.receive("5", delivery_date=date(2026, 10, 2), lot="SYN-LOT-B")
    owed = _invoice(world, billed, 1_000, "SYN-INV-F1")
    draft = suppliers.start_invoice(
        world.authority(), supplier=world.supplier, reference="SYN-INV-F2",
        invoice_date=date(2026, 11, 3), stated_total=lcu(500),
    )  # fmt: skip
    suppliers.add_line(world.authority(), draft.pk, draft.version, amount=lcu(500),
                       receipt_line_id=unbilled.pk, quantity="5")  # fmt: skip
    draft.refresh_from_db()
    opening = supplier_money.start_opening(
        world.authority(), supplier=world.supplier, kind="credit", basis="aggregate",
        cutoff_date=date(2026, 10, 31), amount=lcu(50), evidence="SYN statement",
    )  # fmt: skip
    standing_credit = supplier_money.post_credit(
        world.ctx(), key=uuid.uuid4(), supplier_id=world.supplier.pk, reference="SYN-CN-F0",
        credit_date=date(2026, 11, 3), amount=lcu(200), basis="return", evidence="SYN note",
    )  # fmt: skip
    supplier_money.pay_supplier(world.ctx(), key=uuid.uuid4(), supplier_id=world.supplier.pk,
                                cash_account_id=world.cash.till.pk, amount=lcu(300),
                                advance=True)  # fmt: skip
    layer = suppliers.receipt_layer(billed)
    assert layer is not None
    sent = returns.dispatch_return(
        world.ctx(world.keeper), key=uuid.uuid4(), supplier_id=world.supplier.pk,
        dispatch_date=date(2026, 11, 3), reference="SYN-RN-F0", reason="expired",
        lines=[returns.ReturnLineInput(layer.pk, "2", "SYN agreed by phone")],
    )  # fmt: skip
    returned = SupplierReturnLine.objects.get(supplier_return__document_id=sent.document_id)
    credit_row = SupplierCredit.objects.get(document_id=standing_credit.document_id)
    unapplied = {kind: settlement for settlement, kind, _ in
                 supplier_money.unapplied_settlements(world.supplier)}  # fmt: skip
    to_reverse = supplier_money.pay_supplier(
        world.ctx(), key=uuid.uuid4(), supplier_id=world.supplier.pk,
        cash_account_id=world.cash.till.pk, amount=lcu(100), allocations=[(owed.pk, lcu(100))],
    )  # fmt: skip
    refund_to_reverse = supplier_money.receive_refund(
        world.ctx(), key=uuid.uuid4(), settlement_id=unapplied["credit"].pk,
        cash_account_id=world.cash.till.pk, amount=lcu(50), evidence="SYN slip",
    )  # fmt: skip
    who = world.ctx

    return {
        "invoice": lambda key, ctx=None: suppliers.post_invoice(
            ctx or who(world.reviewer), key=key, invoice_id=draft.pk, version=draft.version,
            variance_seen=suppliers.variance(draft).token),
        "opening": lambda key, ctx=None: supplier_money.post_opening(
            ctx or who(world.reviewer), key=key, opening_id=opening.pk, version=opening.version),
        "credit": lambda key, ctx=None: supplier_money.post_credit(
            ctx or who(), key=key, supplier_id=world.supplier.pk, reference="SYN-CN-F1",
            credit_date=date(2026, 11, 3), amount=lcu(100), basis="return",
            evidence="SYN note", allocations=[(owed.pk, lcu(100))],
            return_links=[(returned.pk, "1")]),
        "payment": lambda key, ctx=None: supplier_money.pay_supplier(
            ctx or who(), key=key, supplier_id=world.supplier.pk,
            cash_account_id=world.cash.till.pk, amount=lcu(500),
            allocations=[(owed.pk, lcu(400))], advance=True),
        "advance application": lambda key, ctx=None: supplier_money.apply_unapplied(
            ctx or who(), key=key, settlement_id=unapplied["advance"].pk,
            allocations=[(owed.pk, lcu(100))]),
        "credit application": lambda key, ctx=None: supplier_money.apply_unapplied(
            ctx or who(), key=key, settlement_id=unapplied["credit"].pk,
            allocations=[(owed.pk, lcu(100))]),
        "refund": lambda key, ctx=None: supplier_money.receive_refund(
            ctx or who(), key=key, settlement_id=unapplied["advance"].pk,
            cash_account_id=world.cash.till.pk, amount=lcu(100), evidence="SYN slip"),
        "return": lambda key, ctx=None: returns.dispatch_return(
            ctx or who(world.keeper), key=key, supplier_id=world.supplier.pk,
            dispatch_date=date(2026, 11, 3), reference="SYN-RN-F1", reason="damaged",
            lines=[returns.ReturnLineInput(layer.pk, "1", "SYN agreed by phone")]),
        "return link": lambda key, ctx=None: supplier_returns.link_settlement(
            ctx or who(), key=key, return_line_id=returned.pk, kind="credit", quantity="1",
            credit_id=credit_row.pk, amount=lcu(100)),
        "reversal": lambda key, ctx=None: reverse_document(
            ctx or who(), key=key, document_id=to_reverse.document_id,
            reason="SYN entered twice"),
        "refund reversal": lambda key, ctx=None: reverse_document(
            ctx or who(), key=key, document_id=refund_to_reverse.document_id,
            reason="SYN cheque bounced"),
    }  # fmt: skip


def _invoice(world: SupplierWorld, line: Any, total: int, ref: str) -> Obligation:
    draft = suppliers.start_invoice(
        world.authority(), supplier=world.supplier, reference=ref,
        invoice_date=date(2026, 11, 3), stated_total=lcu(total),
    )  # fmt: skip
    suppliers.add_line(world.authority(), draft.pk, draft.version, amount=lcu(total),
                       receipt_line_id=line.pk, quantity=str(line.accepted_base))  # fmt: skip
    draft.refresh_from_db()
    world.post_invoice(draft)
    obligation = SupplierInvoice.objects.get(pk=draft.pk).obligation
    assert obligation is not None
    return obligation


NAMES = [
    "invoice", "opening", "credit", "payment", "advance application", "credit application",
    "refund", "return", "return link", "reversal", "refund reversal",
]  # fmt: skip
WITHOUT_JOURNAL = {"credit application", "return link", "return"}


@pytest.mark.parametrize("name", NAMES)
def test_a_fault_at_any_checkpoint_rolls_the_whole_command_back(
    supplier_world: SupplierWorld, name: str
) -> None:
    command = prepared(supplier_world)[name]
    points = reached(command)
    expected = {"after_document", "after_audit", "before_commit"}
    if name not in WITHOUT_JOURNAL:
        expected.add("after_journal")
    assert expected <= set(points), points
    before = counts()
    key = uuid.uuid4()
    for point in dict.fromkeys(points):
        with faults.inject(faults.fail_at(point)), pytest.raises(faults.InjectedFault):
            command(key)
        assert counts() == before, (name, point)
    outcome = command(key)  # the key was never taken: the same command now posts once
    assert not outcome.replayed
    assert PostedDocument.objects.filter(operation_key=key).count() >= 1


@pytest.mark.parametrize("name", NAMES)
def test_every_s06_command_is_refused_on_a_closed_posting_date(
    supplier_world: SupplierWorld, name: str
) -> None:
    """Close today from tomorrow's clock, then run the command as of today: its posting date
    is closed, so nothing is posted (PERIOD_CLOSED); the source dates are untouched."""
    world = supplier_world
    command = prepared(world)[name]
    tomorrow = world.at + timedelta(days=1)
    periods.close_period(Authority(world.cash.poster, mfa_verified=True, at=tomorrow),
                         through=world.at.date(), reason="SYN day end")  # fmt: skip
    before = counts()
    with pytest.raises(ClinicError) as closed:
        command(uuid.uuid4())
    assert closed.value.code is ErrorCode.PERIOD_CLOSED, closed.value
    assert counts() == before
