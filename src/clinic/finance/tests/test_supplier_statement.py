"""S06 supplier statement and timeline (UI-31; T08, T09, T13).

One timeline explains the balance; the totals tie to the supplier control accounts. Expected
values are worked by hand from synthetic inputs (LCU/2).
"""

from __future__ import annotations

import uuid
from datetime import date, timedelta

import pytest

from clinic.finance import supplier_money, supplier_statement, suppliers
from clinic.finance.models import Obligation, SupplierInvoice
from clinic.finance.supplier_testing import SupplierWorld
from clinic.finance.testing import make_person
from clinic.identity.permissions import Authority
from clinic.operations import reversal
from clinic.operations.testing import lcu
from clinic.purchasing import returns
from clinic.purchasing.models import DeliveryCheckLine, SupplierReturnLine
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db


def invoice(world: SupplierWorld, line: DeliveryCheckLine, total: int, ref: str) -> Obligation:
    draft = suppliers.start_invoice(
        world.authority(), supplier=line.check_document.supplier, reference=ref,
        invoice_date=date(2026, 11, 3), stated_total=lcu(total),
    )  # fmt: skip
    suppliers.add_line(world.authority(), draft.pk, draft.version, amount=lcu(total),
                       receipt_line_id=line.pk, quantity=str(line.accepted_base))  # fmt: skip
    draft.refresh_from_db()
    world.post_invoice(draft)
    obligation = SupplierInvoice.objects.get(pk=draft.pk).obligation
    assert obligation is not None
    return obligation


def opening_credit(world: SupplierWorld, amount: int) -> None:
    draft = supplier_money.start_opening(
        world.authority(), supplier=world.supplier, kind="credit", basis="aggregate",
        cutoff_date=date(2026, 10, 31), amount=lcu(amount), evidence="SYN statement",
    )  # fmt: skip
    supplier_money.post_opening(world.ctx(world.reviewer), key=uuid.uuid4(), opening_id=draft.pk,
                                version=draft.version)  # fmt: skip


def later(world: SupplierWorld) -> None:
    """Move the synthetic clock on a minute, so documents are posted in a visible order."""
    world.at += timedelta(minutes=1)


def busy_supplier(world: SupplierWorld) -> Obligation:
    """Goods, an invoice, a part payment, a return settled by an applied credit, an advance
    and an opening credit."""
    world.fund(5_000)
    later(world)
    line = world.receive("10", delivery_date=date(2026, 10, 1))
    owed = invoice(world, line, 1_000, "SYN-INV-1")
    later(world)
    supplier_money.pay_supplier(world.ctx(), key=uuid.uuid4(), supplier_id=world.supplier.pk,
                                cash_account_id=world.cash.till.pk, amount=lcu(400),
                                allocations=[(owed.pk, lcu(400))])  # fmt: skip
    later(world)
    layer = suppliers.receipt_layer(line)
    assert layer is not None
    sent = returns.dispatch_return(
        world.ctx(world.keeper), key=uuid.uuid4(), supplier_id=world.supplier.pk,
        dispatch_date=date(2026, 11, 3), reference="SYN-RN-1", reason="expired",
        lines=[returns.ReturnLineInput(layer.pk, "1", "SYN agreed by phone")],
    )  # fmt: skip
    returned = SupplierReturnLine.objects.get(supplier_return__document_id=sent.document_id)
    later(world)
    supplier_money.post_credit(
        world.ctx(), key=uuid.uuid4(), supplier_id=world.supplier.pk, reference="SYN-CN-1",
        credit_date=date(2026, 11, 3), amount=lcu(100), basis="return", evidence="SYN note",
        allocations=[(owed.pk, lcu(100))], return_links=[(returned.pk, "1")],
    )  # fmt: skip
    later(world)
    supplier_money.pay_supplier(world.ctx(), key=uuid.uuid4(), supplier_id=world.supplier.pk,
                                cash_account_id=world.cash.till.pk, amount=lcu(300),
                                advance=True)  # fmt: skip
    later(world)
    opening_credit(world, 50)
    return owed


def test_one_timeline_explains_the_balance(supplier_world: SupplierWorld) -> None:
    world = supplier_world
    owed = busy_supplier(world)
    view = supplier_statement.statement(world.authority(), world.supplier)
    totals = view.totals
    assert (totals.gross_payable, totals.advances, totals.credits) == (500, 300, 50)
    assert totals.net == 150
    assert totals.reconciled
    assert (totals.payable_control, totals.advance_control) == (450, 300)
    [item] = view.open_items
    assert (item.obligation_id, item.remaining_minor, item.amount_minor) == (owed.pk, 500, 1_000)
    assert sorted(u.kind for u in view.unapplied) == ["advance", "credit"]
    assert view.pending_returns == []
    kinds = [event.kind for event in view.timeline]
    assert kinds == [
        "goods", "invoice", "payment", "return", "credit", "return_settlement", "payment",
        "opening",
    ]  # fmt: skip
    effects = {event.kind: event.effect for event in view.timeline}
    assert effects["goods"] == "Stock in; no money"
    assert effects["return"].startswith("Stock out; no money")
    assert effects["invoice"] == "Payable up; no stock, no cash"


def test_a_pending_return_and_an_unknown_policy_are_visible(
    supplier_world: SupplierWorld,
) -> None:
    world = supplier_world
    line = world.receive("10", delivery_date=date(2026, 10, 1))
    layer = suppliers.receipt_layer(line)
    assert layer is not None
    returns.dispatch_return(
        world.ctx(world.keeper), key=uuid.uuid4(), supplier_id=world.supplier.pk,
        dispatch_date=date(2026, 11, 3), reference="SYN-RN-2", reason="damaged",
        lines=[returns.ReturnLineInput(layer.pk, "2", "SYN agreed")],
    )  # fmt: skip
    view = supplier_statement.statement(world.authority(), world.supplier)
    assert view.policy_label == returns.POLICY_UNKNOWN
    assert "three months after delivery" in view.reported_notice
    [pending] = view.pending_returns
    assert (str(pending.pending), pending.period_label) == ("2.000000", returns.POLICY_UNKNOWN)
    assert view.totals.net == 0


def test_a_reversed_invoice_stays_in_the_timeline_marked_reversed(
    supplier_world: SupplierWorld,
) -> None:
    world = supplier_world
    line = world.receive("10")
    owed = invoice(world, line, 1_000, "SYN-INV-9")
    reversal.reverse_document(world.ctx(), key=uuid.uuid4(), document_id=owed.document_id,
                              reason="SYN entered twice")  # fmt: skip
    view = supplier_statement.statement(world.authority(), world.supplier)
    assert view.totals.gross_payable == 0
    assert view.totals.reconciled
    by_kind = {event.kind: event for event in view.timeline}
    assert by_kind["invoice"].reversed is True
    assert by_kind["reversal"].label.startswith("Reversal of SIV-")


def test_the_supplier_controls_tie_across_suppliers(supplier_world: SupplierWorld) -> None:
    world = supplier_world
    busy_supplier(world)
    other_line = world.receive("5", supplier=world.other_supplier, reference="SYN-DN-OTHER")
    invoice(world, other_line, 700, "SYN-OTHER-1")
    payable, expected_payable, advance, expected_advance = supplier_statement.control_totals()
    assert (payable, expected_payable) == (1_150, 1_150)
    assert (advance, expected_advance) == (300, 300)


def test_the_statement_needs_supplier_read(supplier_world: SupplierWorld) -> None:
    world = supplier_world
    nobody = make_person("syn-nobody-s06", ["stock.read"], world.at)
    with pytest.raises(ClinicError) as refused:
        supplier_statement.statement(
            Authority(nobody, mfa_verified=True, at=world.at), world.supplier
        )
    assert refused.value.code is ErrorCode.FORBIDDEN
