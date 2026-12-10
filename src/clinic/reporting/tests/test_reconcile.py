"""S09 acceptance: the totals reconcile across the overview, the category pages, the report pages
and the source screens and services (on-hand, payable, cash, expense, open cases, awaiting
review), and every figure drills down to the transactions behind it.

The expected values are the sources' own: S05's case and period functions, S06's supplier
statement, S07's money summary and recorded balance, S03's awaiting-verification list and the
stock balance projection. The reports under test compute from the posted records themselves.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from django.test import Client

from clinic.finance import cash, supplier_money, supplier_statement, suppliers
from clinic.finance import reports as finance_reports
from clinic.finance.models import Obligation, SupplierInvoice
from clinic.finance.supplier_testing import SupplierWorld
from clinic.finance.templatetags.finance_tags import money
from clinic.inventory.models import StockBalance
from clinic.operations.testing import lcu
from clinic.purchasing import receiving
from clinic.reconciliation import cases, periods
from clinic.reconciliation.models import ReconciliationPeriod
from clinic.reconciliation.testing import CountWorld
from clinic.reporting.testing import cells, day, read
from clinic.reporting.tests.test_review_purchasing_metrics import rec01, saved_not_verified

pytestmark = pytest.mark.django_db

DOCTOR = ["report.stock", "report.finance", "audit.read", "data.export"]
VIEW_ALL = ["report.stock", "report.finance", "audit.read", "case.notify", "cash.close"]


def at(world: SupplierWorld, when: Any) -> None:
    world.at = world.cash.at = when


@pytest.fixture
def busy(
    period_world: CountWorld, supplier_world: SupplierWorld, frozen_clock: Any
) -> tuple[CountWorld, SupplierWorld]:
    """Stock, an open case and a period awaiting review (REC-01), a supplier with an invoice, a
    part payment and an advance, an expense awaiting payment, a saved delivery check and a cash
    close awaiting review."""
    rec01(period_world, frozen_clock)
    world = supplier_world
    at(world, day(11, 3))
    world.fund(2_000)
    line = world.receive("100", "20")
    draft = suppliers.start_invoice(
        world.authority(), supplier=world.supplier, reference="SYN-INV-1",
        invoice_date=date(2026, 11, 3), stated_total=lcu(1_000),
    )  # fmt: skip
    suppliers.add_line(world.authority(), draft.pk, draft.version, amount=lcu(1_000),
                       receipt_line_id=line.pk, quantity="100")  # fmt: skip
    draft.refresh_from_db()
    world.post_invoice(draft)
    owed = SupplierInvoice.objects.get(pk=draft.pk).obligation
    assert isinstance(owed, Obligation)
    supplier_money.pay_supplier(
        world.ctx(), key=uuid.uuid4(), supplier_id=world.supplier.pk,
        cash_account_id=world.cash.till.pk, amount=lcu(400), allocations=[(owed.pk, lcu(400))],
    )  # fmt: skip
    supplier_money.pay_supplier(
        world.ctx(), key=uuid.uuid4(), supplier_id=world.supplier.pk,
        cash_account_id=world.cash.till.pk, amount=lcu(100), advance=True,
    )  # fmt: skip
    cash.post_expense(
        world.cash.ctx(), key=uuid.uuid4(),
        expense=cash.ExpenseInput(category_id=world.cash.utilities.pk, payee="SYN Power",
                                  amount=lcu(50)),
    )  # fmt: skip
    cash.post_expense(
        world.cash.ctx(), key=uuid.uuid4(),
        expense=cash.ExpenseInput(category_id=world.cash.cleaning.pk, payee="SYN Clean",
                                  amount=lcu(30)),
        pay_from=world.cash.till.pk,
    )  # fmt: skip
    saved_not_verified(world)
    at(world, day(11, 5))
    cash.record_cash_close(
        world.cash.ctx(), key=uuid.uuid4(), cash_account_id=world.cash.till.pk,
        cutoff_date=date(2026, 11, 5), counted=lcu(1_400), evidence="SYN counted",
    )  # fmt: skip
    frozen_clock.current = day(11, 10)
    return period_world, world


def first_figure(viewer: Any, key: str, name: str) -> Any:
    return figure(read(viewer, key, {}), name)


def figure(report: Any, key: str) -> Any:
    return next(f.value for f in report.figures if f.key == key)


def test_the_reports_agree_with_the_source_services(
    busy: tuple[CountWorld, SupplierWorld], client_for: Callable[..., Client]
) -> None:
    counts, world = busy
    from clinic.finance.testing import make_person
    from clinic.identity.permissions import Authority

    viewer = Authority(
        make_person("syn-all-viewer", [*DOCTOR, "case.notify"], day(11, 10)),
        mfa_verified=True,
        at=day(11, 10),
    )

    # on-hand: per item, the live projection of the stock balances
    stock = read(viewer, "on-hand", {})
    for item in (counts.item, world.item):
        projection = sum(
            (b.quantity for b in StockBalance.objects.filter(batch__item=item)), Decimal(0)
        )
        [row] = [r for r in stock.rows if r.cells["item"] == str(item)]
        assert Decimal(row.cells["on_hand"]) == projection

    # supplier payable, advances, net: the supplier statement (gross less credits, advances, net)
    totals = supplier_statement.statement(world.authority(world.clerk), world.supplier).totals
    position = read(viewer, "supplier-payable", {"supplier": str(world.supplier.pk)})
    owed = position.rows[0].cells
    assert (owed["payable"], owed["advances"], owed["net"]) == (
        totals.gross_payable - totals.credits,
        totals.advances,
        totals.net,
    )
    assert (owed["payable"], owed["advances"], owed["net"]) == (600, 100, 500)

    # cash: the recorded balance of the till and S07's own position for the same period
    flow = read(viewer, "cash-flow", {"from": "2026-11-01"})
    till = next(r for r in flow.rows if r.cells["account"] == world.cash.till.account.name)
    assert till.cells["closing"] == cash.recorded_balance(world.cash.till) == 1_470
    position_s07 = finance_reports.cash_position(
        world.cash.till, date(2026, 11, 1), date(2026, 11, 10)
    )
    assert (till.cells["cash_in"], till.cells["cash_out"], till.cells["opening"]) == (
        position_s07.cash_in,
        position_s07.cash_out,
        position_s07.opening,
    )

    # operating expense: S07's money summary (accrued in the period, unrestricted accounts)
    expense = read(viewer, "operating-expense", {"from": "2026-11-01"})
    summary = finance_reports.money_summary(viewer, date(2026, 11, 1), date(2026, 11, 10))
    assert figure(expense, "permitted_total") == summary.expenses_accrued == 80

    # open money items against the same summary
    items = {r.cells["what"]: r.cells for r in read(viewer, "money-open-items", {}).rows}
    assert items["Expenses awaiting payment"]["count"] == summary.expenses_open_count == 1
    assert items["Expenses awaiting payment"]["amount"] == summary.expenses_open_due == 50
    assert items["Cash closes awaiting review"]["count"] == summary.awaiting_review_count == 1

    # open cases and reconciliations awaiting review: S05's own lists
    open_cases = read(viewer, "open-cases", {})
    assert figure(open_cases, "open_cases") == cases.open_cases().count() == 1
    period = ReconciliationPeriod.objects.get()
    awaiting = read(viewer, "reconciliations-awaiting-review", {})
    assert figure(awaiting, "awaiting") == 1
    assert awaiting.rows[0].cells["state"] == periods.STATES[periods.compute(period).state]

    # receipts awaiting verification: S03's list
    queue = read(viewer, "awaiting-verification", {})
    assert figure(queue, "awaiting") == len(receiving.awaiting_verification()) == 1


def test_the_overview_counts_equal_the_sum_of_what_each_category_page_holds(
    busy: tuple[CountWorld, SupplierWorld], client_for: Callable[..., Client]
) -> None:
    client = client_for(*VIEW_ALL)
    overview = client.get("/overview/").content.decode()
    shown = {
        label: int(count)
        for label, count in re.findall(
            r'<a href="/overview/[a-z]+/">([^<]+)</a></strong></td>\s*<td data-label="Exceptions" '
            r'class="num">(\d+)</td>',
            overview,
        )
    }
    assert set(shown) == {"Review", "Stock watch", "Purchasing", "Money"}
    from clinic.finance.testing import make_person
    from clinic.identity.permissions import Authority

    viewer = Authority(
        make_person("syn-sum-viewer", VIEW_ALL, day(11, 10)), mfa_verified=True, at=day(11, 10)
    )
    assert shown["Review"] == (
        first_figure(viewer, "reconciliations-awaiting-review", "awaiting")
        + first_figure(viewer, "open-cases", "open_cases")
        + first_figure(viewer, "work-awaiting-review", "work")
    )
    assert shown["Stock watch"] == (
        first_figure(viewer, "near-expiry", "near_expiry")
        + first_figure(viewer, "return-deadlines", "deadlines")
        + first_figure(viewer, "last-count", "never_or_overdue")
    )
    assert shown["Purchasing"] == first_figure(
        viewer, "awaiting-verification", "awaiting"
    ) + first_figure(viewer, "order-lines-not-supplied", "lines")
    assert shown["Money"] == first_figure(viewer, "money-open-items", "open_items")
    assert shown["Review"] > 0 and shown["Money"] > 0
    # the card each category page shows carries the same headline figures
    for path, key, name in (
        ("/overview/review/", "open-cases", "open_cases"),
        ("/overview/purchasing/", "awaiting-verification", "awaiting"),
    ):
        page = client.get(path).content.decode()
        value = first_figure(viewer, key, name)
        assert re.search(rf"<dd>{value}</dd>", page), (path, value)
    # the money page shows the formatted figures of the reports it summarizes
    money_page = client.get("/overview/money/").content.decode()
    assert money(600) in money_page and money(500) in money_page and money(80) in money_page


def test_every_figure_drills_down_to_the_transactions_behind_it(
    busy: tuple[CountWorld, SupplierWorld], client_for: Callable[..., Client]
) -> None:
    counts, world = busy
    from clinic.finance.testing import make_person
    from clinic.identity.permissions import Authority

    viewer = Authority(
        make_person("syn-drill-viewer", DOCTOR, day(11, 10)), mfa_verified=True, at=day(11, 10)
    )
    # on-hand of an item = the sum of its listed movements
    for item in (counts.item, world.item):
        listed = read(viewer, "on-hand", {"view": "transactions", "item": str(item.pk)})
        total = sum(Decimal(v) for v in cells(listed, "change"))
        [row] = [r for r in read(viewer, "on-hand", {}).rows if r.cells["item"] == str(item)]
        assert total == Decimal(row.cells["on_hand"])
        assert all(row.link.startswith("/history/") for row in listed.rows)
    # supplier position = the sum of its lines (payable lines add, advance lines add to advances)
    lines = read(viewer, "supplier-payable", {"view": "transactions"})
    payable = sum(r.cells["amount"] for r in lines.rows if r.cells["side"] == "Payable")
    advance = sum(r.cells["amount"] for r in lines.rows if r.cells["side"] == "Advance")
    assert (payable, advance) == (600, 100)
    # cash in and out: the lines of each account sum to closing less opening
    flow = read(viewer, "cash-flow", {"from": "2026-11-01"})
    for account in flow.rows:
        link = account.link
        assert "view=transactions" in link and "account=" in link
    till = world.cash.till
    drilled = read(
        viewer, "cash-flow", {"from": "2026-11-01", "view": "transactions", "account": str(till.pk)}
    )
    lines_in, lines_out = sum(cells(drilled, "cash_in")), sum(cells(drilled, "cash_out"))
    assert lines_in - lines_out == cash.recorded_balance(till) == 1_470
    till_summary = next(r for r in flow.rows if r.cells["account"] == till.account.name)
    assert (lines_in, lines_out) == (till_summary.cells["cash_in"], till_summary.cells["cash_out"])
    assert [f.value for f in drilled.figures] == [lines_in, lines_out]  # in and out apart
    assert all(r.link.startswith("/history/") for r in drilled.rows)
    # operating expense per category = its journal lines
    categories = read(viewer, "operating-expense", {"from": "2026-11-01"})
    assert sorted(cells(categories, "amount")) == [30, 50]
    lines = read(viewer, "operating-expense", {"from": "2026-11-01", "view": "transactions"})
    assert sorted(cells(lines, "amount")) == [30, 50]
