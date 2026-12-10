"""S09 money metrics: supplier position, cash in and out, variance, operating expense, open items
and pay, against hand-worked synthetic amounts (LCU/2 minor units; SYN-01 style).

Each expected figure is written out from the inputs, never read back from the code under test.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import date
from typing import Any

import pytest

from clinic.finance import cash, supplier_money, supplier_statement, suppliers
from clinic.finance.models import Obligation, SupplierInvoice
from clinic.finance.supplier_testing import SupplierWorld
from clinic.identity.permissions import Authority
from clinic.operations.kernel import Outcome
from clinic.operations.reversal import reverse_document
from clinic.operations.testing import lcu
from clinic.people.testing import PayWorld, accrue
from clinic.people.testing import pay as pay_salary
from clinic.reporting.envelope import WITHHELD
from clinic.reporting.testing import cells, day, read
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db

Viewer = Callable[..., Authority]


def at(world: SupplierWorld, when: Any) -> None:
    """Move the supplier world's synthetic time (and its cash world's) to ``when``."""
    world.at = when
    world.cash.at = when


def invoice(
    world: SupplierWorld, total: int, reference: str, *, quantity: str = "10"
) -> Obligation:
    line = world.receive(quantity, delivery_date=date(2026, 11, 2))
    draft = suppliers.start_invoice(
        world.authority(),
        supplier=world.supplier,
        reference=reference,
        invoice_date=date(2026, 11, 3),
        stated_total=lcu(total),
    )
    suppliers.add_line(
        world.authority(),
        draft.pk,
        draft.version,
        amount=lcu(total),
        receipt_line_id=line.pk,
        quantity=quantity,
    )
    draft.refresh_from_db()
    world.post_invoice(draft)
    obligation = SupplierInvoice.objects.get(pk=draft.pk).obligation
    assert obligation is not None
    return obligation


def pay_supplier(
    world: SupplierWorld, amount: int, *allocations: tuple[Obligation, int], **kw: Any
) -> Outcome:
    return supplier_money.pay_supplier(
        world.ctx(),
        key=uuid.uuid4(),
        supplier_id=world.supplier.pk,
        cash_account_id=world.cash.till.pk,
        amount=lcu(amount),
        allocations=[(o.pk, lcu(m)) for o, m in allocations],
        **kw,
    )


def row_for(report: Any, column: str, value: str) -> Any:
    return next(row for row in report.rows if row.cells[column] == value)


# --- supplier payable, advances and net ---


def test_syn01_a_1000_invoice_less_a_400_payment_leaves_600_payable_by_cutoff(
    supplier_world: SupplierWorld, viewer: Viewer, frozen_clock: Any
) -> None:
    world = supplier_world
    at(world, day(11, 3))
    world.fund(5_000)
    owed = invoice(world, 1_000, "SYN-INV-1")
    at(world, day(11, 4))
    pay_supplier(world, 400, (owed, 400))
    frozen_clock.current = day(11, 10)
    seeing = viewer("report.finance")
    name = world.supplier.name
    today = row_for(read(seeing, "supplier-payable", {}), "supplier", name)
    assert (today.cells["payable"], today.cells["advances"], today.cells["net"]) == (600, 0, 600)
    before = read(seeing, "supplier-payable", {"as_of": "2026-11-03"})
    assert row_for(before, "supplier", name).cells["payable"] == 1_000
    empty = read(seeing, "supplier-payable", {"as_of": "2026-11-02"})
    assert [r for r in empty.rows if r.cells["supplier"] == name] == []  # nothing yet, not zero


def test_payable_advances_and_net_agree_with_the_supplier_statement_and_the_controls(
    supplier_world: SupplierWorld, viewer: Viewer, frozen_clock: Any
) -> None:
    """Invoice 1000, payment 400, advance 300, credit 50 unapplied: the statement says gross 600,
    advances 300, credits 50, net 250; the payable control (gross less credits) is 550."""
    world = supplier_world
    at(world, day(11, 3))
    world.fund(5_000)
    owed = invoice(world, 1_000, "SYN-INV-1")
    pay_supplier(world, 400, (owed, 400))
    pay_supplier(world, 300, advance=True)
    supplier_money.post_credit(
        world.ctx(),
        key=uuid.uuid4(),
        supplier_id=world.supplier.pk,
        reference="SYN-CN-1",
        credit_date=date(2026, 11, 3),
        amount=lcu(50),
        basis="price",
        evidence="SYN note",
    )
    frozen_clock.current = day(11, 10)
    statement = supplier_statement.statement(world.authority(), world.supplier).totals
    seeing = viewer("report.finance")
    report = read(seeing, "supplier-payable", {"supplier": str(world.supplier.pk)})
    row = row_for(report, "supplier", world.supplier.name)
    assert (statement.gross_payable, statement.advances, statement.credits) == (600, 300, 50)
    # the report's payable is the statement's gross less recognized credits (the payable control)
    assert row.cells["payable"] == 550 == statement.gross_payable - statement.credits
    assert row.cells["advances"] == 300 == statement.advances
    assert row.cells["net"] == 250 == statement.net


def test_the_supplier_drill_down_lists_every_line_and_sums_to_the_figure(
    supplier_world: SupplierWorld, viewer: Viewer, frozen_clock: Any
) -> None:
    world = supplier_world
    at(world, day(11, 3))
    world.fund(5_000)
    owed = invoice(world, 1_000, "SYN-INV-1")
    at(world, day(11, 4))
    paid = pay_supplier(world, 400, (owed, 400))
    at(world, day(11, 6))
    reverse_document(
        world.ctx(world.reviewer),
        key=uuid.uuid4(),
        document_id=paid.document_id,
        reason="SYN entered twice",
    )
    frozen_clock.current = day(11, 10)
    seeing = viewer("report.finance", "audit.read")
    query = {"supplier": str(world.supplier.pk)}
    listed = read(seeing, "supplier-payable", {**query, "view": "transactions"})
    # invoice +1000, payment -400, the reversal's own opposite line +400
    assert sorted(cells(listed, "amount")) == [-400, 400, 1_000]
    assert (
        sum(cells(listed, "amount"))
        == 1_000
        == read(seeing, "supplier-payable", query).rows[0].cells["net"]
    )
    assert all(row.link.startswith("/history/") for row in listed.rows)
    # at a cutoff between the payment and its reversal the payment stands alone; at the reversal's
    # own date the pair nets to zero exactly once
    for cutoff, expected in (("2026-11-05", 600), ("2026-11-06", 1_000), ("2026-11-09", 1_000)):
        report = read(seeing, "supplier-payable", {**query, "as_of": cutoff})
        assert report.rows[0].cells["net"] == expected, cutoff


def test_a_viewer_without_the_finance_report_cannot_open_the_supplier_figures(
    viewer: Viewer, frozen_clock: Any
) -> None:
    frozen_clock.current = day(11, 10)
    with pytest.raises(ClinicError) as raised:
        read(viewer("report.stock", "audit.read"), "supplier-payable", {})
    assert raised.value.code is ErrorCode.FORBIDDEN


# --- cash in and out, transfers, restricted accounts ---


@pytest.fixture
def pay_world(frozen_clock: Any) -> PayWorld:
    from clinic.people.testing import build_pay_world

    return build_pay_world(frozen_clock.now())


def till_row(report: Any, world: SupplierWorld) -> Any:
    return row_for(report, "account", world.cash.till.account.name)


def test_cash_in_out_and_transfers_for_a_period_reconcile_to_the_recorded_balance(
    supplier_world: SupplierWorld, viewer: Viewer, frozen_clock: Any
) -> None:
    world = supplier_world
    at(world, day(11, 3))
    world.fund(2_000)
    at(world, day(11, 4))
    pay_supplier(world, 400, advance=True)
    cash.post_expense(
        world.cash.ctx(),
        key=uuid.uuid4(),
        expense=cash.ExpenseInput(
            category_id=world.cash.utilities.pk, payee="SYN Power", amount=lcu(50)
        ),
        pay_from=world.cash.till.pk,
    )
    at(world, day(11, 5))
    cash.transfer_cash(
        world.cash.ctx(),
        key=uuid.uuid4(),
        source_id=world.cash.till.pk,
        target_id=world.cash.bank.pk,
        amount=lcu(300),
    )
    frozen_clock.current = day(11, 10)
    seeing = viewer("report.finance")
    period = read(seeing, "cash-flow", {"from": "2026-11-04", "as_of": "2026-11-05"})
    till = till_row(period, world)
    assert (till.cells["opening"], till.cells["cash_in"], till.cells["cash_out"]) == (2_000, 0, 450)
    assert (till.cells["transfers_in"], till.cells["transfers_out"]) == (0, 300)
    assert till.cells["closing"] == 1_250 == cash.recorded_balance(world.cash.till)
    bank = row_for(period, "account", world.cash.bank.account.name)
    assert (bank.cells["transfers_in"], bank.cells["closing"]) == (300, 300)
    # the transfer is not cash in or out: the two sides net to zero across the accounts shown
    assert sum(r.cells["transfers_in"] - r.cells["transfers_out"] for r in period.rows) == 0
    whole = read(seeing, "cash-flow", {"from": "2026-11-01", "as_of": "2026-11-05"})
    assert till_row(whole, world).cells["cash_in"] == 2_000


def test_a_salary_paying_account_and_what_moved_to_it_never_reach_a_viewer_without_cash_full(
    supplier_world: SupplierWorld, pay_world: PayWorld, viewer: Viewer, frozen_clock: Any
) -> None:
    world = supplier_world
    at(world, day(11, 3))
    world.fund(2_000)
    cash.transfer_cash(
        world.cash.ctx(),
        key=uuid.uuid4(),
        source_id=world.cash.till.pk,
        target_id=pay_world.salary.pk,
        amount=lcu(500),
    )
    frozen_clock.current = day(11, 10)
    ordinary = read(viewer("report.finance"), "cash-flow", {"from": "2026-11-01"})
    names = cells(ordinary, "account")
    assert pay_world.salary.account.name not in names
    # money sent to an account the viewer may not see is in no figure: the till's cash out, opening
    # and closing would include it, so they are withheld (G09-01); cash in has nothing hidden
    till = till_row(ordinary, world)
    assert (till.cells["cash_out"], till.cells["transfers_out"]) == (WITHHELD, 0)
    assert till.cells["opening"] is WITHHELD and till.cells["closing"] is WITHHELD
    assert till.cells["cash_in"] == 2_000
    assert ordinary.figures[1].value is WITHHELD and ordinary.withheld_count == 1
    assert ordinary.coverage == "incomplete"
    assert ordinary.omitted == ["Cash accounts you may not see"]
    assert "salary" not in repr(ordinary.omitted).lower()
    full = read(viewer("report.finance", "cash.full"), "cash-flow", {"from": "2026-11-01"})
    assert pay_world.salary.account.name in cells(full, "account")
    assert till_row(full, world).cells["transfers_out"] == 500
    assert full.omitted == []


# --- cash variance ---


def test_cash_variance_is_counted_less_expected_and_implies_nothing_else(
    supplier_world: SupplierWorld, viewer: Viewer, frozen_clock: Any
) -> None:
    world = supplier_world
    at(world, day(11, 3))
    world.fund(2_000)
    at(world, day(11, 4))
    cash.post_expense(
        world.cash.ctx(),
        key=uuid.uuid4(),
        expense=cash.ExpenseInput(
            category_id=world.cash.utilities.pk, payee="SYN Power", amount=lcu(50)
        ),
        pay_from=world.cash.till.pk,
    )
    at(world, day(11, 5))
    cash.record_cash_close(
        world.cash.ctx(),
        key=uuid.uuid4(),
        cash_account_id=world.cash.till.pk,
        cutoff_date=date(2026, 11, 5),
        counted=lcu(1_900),
        evidence="SYN counted",
    )
    frozen_clock.current = day(11, 10)
    report = read(viewer("report.finance"), "cash-variance", {"from": "2026-11-01"})
    [row] = report.rows
    assert (row.cells["expected"], row.cells["counted"], row.cells["variance"]) == (
        1_950,
        1_900,
        -50,
    )
    assert row.cells["status"] == "Awaiting review"
    assert report.figures[0].value == -50
    text = " ".join(report.notes).lower()
    assert "no stock correction" in text and "theft" not in text


# --- operating expense in permitted categories ---


def test_operating_expense_is_signed_by_category_and_a_reversal_counts_in_its_own_period(
    supplier_world: SupplierWorld, pay_world: PayWorld, viewer: Viewer, frozen_clock: Any
) -> None:
    world = supplier_world
    at(world, day(11, 3))
    world.fund(2_000)
    at(world, day(11, 4))
    for category, amount in ((world.cash.utilities, 50), (world.cash.cleaning, 30)):
        outcome = cash.post_expense(
            world.cash.ctx(),
            key=uuid.uuid4(),
            expense=cash.ExpenseInput(
                category_id=category.pk, payee="SYN Payee", amount=lcu(amount)
            ),
        )
        if category is world.cash.cleaning:
            cleaning = outcome
    accrue(pay_world, 300)  # pay accrual: restricted, must not appear anywhere below
    at(world, day(11, 6))
    reverse_document(
        world.cash.ctx(),
        key=uuid.uuid4(),
        document_id=cleaning.document_id,
        reason="SYN entered twice",
    )
    frozen_clock.current = day(11, 10)
    seeing = viewer("report.finance")
    first = read(seeing, "operating-expense", {"from": "2026-11-01", "as_of": "2026-11-05"})
    amounts = {row.cells["category"]: row.cells["amount"] for row in first.rows}
    assert amounts == {world.cash.utilities.name: 50, world.cash.cleaning.name: 30}
    assert first.figures[0].value == 80 and "all expense" in first.figures[0].note
    # in the later period only the reversal's own opposite line is inside it: -30, once
    later = read(seeing, "operating-expense", {"from": "2026-11-06", "as_of": "2026-11-10"})
    assert {row.cells["category"]: row.cells["amount"] for row in later.rows} == {
        world.cash.cleaning.name: -30
    }
    # through both periods the original and its reversal net once
    whole = read(seeing, "operating-expense", {"from": "2026-11-01", "as_of": "2026-11-10"})
    assert {row.cells["category"]: row.cells["amount"] for row in whole.rows} == {
        world.cash.utilities.name: 50
    }  # cleaning is 30 - 30: nothing left to list
    assert whole.figures[0].value == 50
    assert whole.omitted == ["Pay is not part of these figures"]


# --- pay ---


def test_pay_is_a_separate_metric_that_needs_its_own_capability(
    pay_world: PayWorld, viewer: Viewer, frozen_clock: Any
) -> None:
    pay_world.fund(1_000)
    original = accrue(pay_world, 300)
    pay_salary(pay_world, original, 200)
    frozen_clock.current = day(11, 10)
    report = read(viewer("payroll.read"), "payroll", {})
    assert [f.value for f in report.figures] == [300, 200, 100]
    assert cells(report, "outstanding") == [100]
    for caps in (
        ["report.finance", "audit.read"],
        ["report.stock"],
        ["cash.full", "report.finance"],
    ):
        with pytest.raises(ClinicError) as raised:
            read(viewer(*caps), "payroll", {})
        assert raised.value.code is ErrorCode.FORBIDDEN


# --- open money items ---


def test_open_money_items_count_waiting_work_and_nothing_else(
    supplier_world: SupplierWorld, viewer: Viewer, frozen_clock: Any
) -> None:
    world = supplier_world
    at(world, day(11, 3))
    world.fund(2_000)
    cash.post_expense(
        world.cash.ctx(),
        key=uuid.uuid4(),
        expense=cash.ExpenseInput(
            category_id=world.cash.utilities.pk, payee="SYN Power", amount=lcu(50)
        ),
    )
    cash.receive_cash(
        world.cash.ctx(),
        key=uuid.uuid4(),
        cash_account_id=world.cash.till.pk,
        amount=lcu(70),
    )
    frozen_clock.current = day(11, 10)
    report = read(viewer("report.finance"), "money-open-items", {})
    rows = {row.cells["what"]: row.cells for row in report.rows}
    assert rows["Expenses awaiting payment"]["count"] == 1
    assert rows["Expenses awaiting payment"]["amount"] == 50
    assert rows["Unclassified cash receipts"]["count"] == 1
    assert report.figures[0].value == 2
    assert report.as_of == date(2026, 11, 10)
