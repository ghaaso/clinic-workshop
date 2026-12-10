"""Findings of the Opus refutation review of S09 (evidence/review-opus.md), each with a test that
fails on the code as it was reviewed and passes now: R1 cash variance by cutoff, R2 pay out of an
export, R3 itemised lines marking a hidden account, R4 one snapshot for the Money page, R5 filters
echoed but not applied, R6 a page cursor in an export, R7 a set-aside after the cutoff, R8 a
transferred layer's cost, R9 `from` on a point-in-time report, R10 a passed return deadline, R12
the anonymous JSON export, and the leading-space formula starter.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import date
from typing import Any

import pytest
from django.test import Client

from clinic.finance import cash, suppliers
from clinic.finance.supplier_testing import SupplierWorld
from clinic.operations.testing import Move, context_for, lcu, post_reference, without_identifiers
from clinic.people.testing import PayWorld, accrue, build_pay_world
from clinic.people.testing import pay as pay_salary
from clinic.purchasing import orders
from clinic.reporting import exports, registry
from clinic.reporting.envelope import WITHHELD
from clinic.reporting.testing import cells, day, read
from clinic.reporting.tests.test_money_metrics import at
from clinic.reporting.tests.test_stock_metrics import invoice_part
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db


# --- R1: cash variance reads the cutoff, not the present ------------------------------------------


def close(world: SupplierWorld, cutoff: date, counted: int) -> None:
    cash.record_cash_close(
        world.cash.ctx(),
        key=uuid.uuid4(),
        cash_account_id=world.cash.till.pk,
        cutoff_date=cutoff,
        counted=lcu(counted),
        evidence="SYN counted",
    )


def test_a_later_close_does_not_change_what_an_earlier_cutoff_says(
    supplier_world: SupplierWorld, viewer: Callable[..., Any], frozen_clock: Any
) -> None:
    world = supplier_world
    at(world, day(11, 3))
    world.fund(2_000)
    at(world, day(11, 4))
    close(world, date(2026, 11, 4), 1_990)  # variance -10
    at(world, day(11, 8))
    close(world, date(2026, 11, 8), 2_000)  # variance 0, recorded later
    frozen_clock.current = day(11, 10)
    seeing = viewer("report.finance")
    early = read(seeing, "cash-variance", {"from": "2026-11-01", "as_of": "2026-11-05"})
    assert cells(early, "variance") == [-10]
    assert cells(early, "status") == ["Awaiting review"]
    assert early.figures[0].value == -10  # not a false zero
    late = read(seeing, "cash-variance", {"from": "2026-11-01", "as_of": "2026-11-09"})
    assert sorted(cells(late, "status")) == ["Awaiting review", "Replaced by a later close"]
    assert late.figures[0].value == 0  # the later close is the latest of the account


def test_a_review_posted_after_the_cutoff_does_not_show_in_an_earlier_report(
    supplier_world: SupplierWorld, viewer: Callable[..., Any], frozen_clock: Any
) -> None:
    from clinic.finance.testing import make_person

    world = supplier_world
    at(world, day(11, 3))
    world.fund(2_000)
    at(world, day(11, 4))
    close(world, date(2026, 11, 4), 1_990)
    from clinic.finance.models import CashClose

    recorded = CashClose.objects.get()
    at(world, day(11, 8))
    second = make_person("syn-second-reviewer", ["cash.close", "cash.full"], day(11, 3))
    cash.review_cash_close(
        context_for(second, day(11, 8)), key=uuid.uuid4(), close_id=recorded.pk, note="SYN seen"
    )
    frozen_clock.current = day(11, 10)
    seeing = viewer("report.finance")
    before = read(seeing, "cash-variance", {"from": "2026-11-01", "as_of": "2026-11-05"})
    assert cells(before, "status") == ["Awaiting review"]
    after = read(seeing, "cash-variance", {"from": "2026-11-01", "as_of": "2026-11-09"})
    assert cells(after, "status")[0].startswith("Reviewed")


# --- R2 and R3: a pay payment never leaves through a file, and no line marks a hidden account -----


@pytest.fixture
def salary_world(
    supplier_world: SupplierWorld, frozen_clock: Any
) -> tuple[SupplierWorld, PayWorld]:
    pay_world = build_pay_world(frozen_clock.now())
    world = supplier_world
    at(world, day(11, 3))
    world.fund(2_000)
    pay_world.fund(5_000)
    original = accrue(pay_world, 4_000)
    pay_salary(pay_world, original, 3_000)
    cash.transfer_cash(
        world.cash.ctx(),
        key=uuid.uuid4(),
        source_id=world.cash.till.pk,
        target_id=pay_world.salary.pk,
        amount=lcu(777),
    )
    frozen_clock.current = day(11, 10)
    return world, pay_world


def test_a_cash_full_holder_still_gets_no_salary_account_line_in_a_file(
    salary_world: tuple[SupplierWorld, PayWorld], client_for: Callable[..., Client]
) -> None:
    _, pay_world = salary_world
    client = client_for("report.finance", "cash.full", "audit.read", "data.export")
    # on screen the holder may see the account, as the cash rules say
    page = client.get("/reports/cash-flow/", {"format": "json", "from": "2026-11-01"}).json()
    assert pay_world.salary.account.name in [row["account"] for row in page["rows"]]
    # in a file no salary-paying account appears, in any exportable money metric or view
    for metric, extra in (
        ("cash-flow", {"from": "2026-11-01"}),
        ("cash-flow", {"from": "2026-11-01", "view": "transactions"}),
        ("cash-variance", {"from": "2026-11-01"}),
        ("money-open-items", {}),
        ("supplier-payable", {"view": "transactions"}),
        ("operating-expense", {"from": "2026-11-01", "view": "transactions"}),
    ):
        response = client.post("/history/export/", {"metric": metric, **extra})
        assert response.status_code == 200, metric
        body = without_identifiers(response.content.decode())
        for token in (pay_world.salary.account.name, "PPY-", "5000", "4000", "3000", "SYN-SAL"):
            assert token not in body, (metric, token)
        if metric.startswith("cash-"):
            assert "Cash accounts you may not see" in body, metric  # the omission is stated
    # the stored manifest says what the file was read with
    from clinic.reporting.models import ReportExport

    scope = ReportExport.objects.filter(metric="cash-flow").first()
    assert scope is not None
    assert "cash.full" not in scope.manifest["permissions_scope"]["capabilities"]


def test_money_moved_to_a_hidden_account_is_neither_listed_nor_added_up(
    salary_world: tuple[SupplierWorld, PayWorld], viewer: Callable[..., Any]
) -> None:
    """R3 as amended by gate finding G09-01: the first fix added hidden lines into one row,
    which still gave each funding transfer's amount through one-day windows. Now they are in no
    row and no figure; the till's figures that would include them are withheld."""
    world, _ = salary_world
    seeing = viewer("report.finance", "audit.read")
    listed = read(
        seeing,
        "cash-flow",
        {"from": "2026-11-01", "view": "transactions", "account": str(world.cash.till.pk)},
    )
    assert "A document you may not open" not in repr([r.cells for r in listed.rows])
    assert 777 not in cells(listed, "cash_out")
    assert "Lines of documents you may not see" in listed.omitted
    summary = read(seeing, "cash-flow", {"from": "2026-11-01"})
    till = next(r for r in summary.rows if r.cells["account"] == world.cash.till.account.name)
    assert till.cells["closing"] is WITHHELD and till.cells["cash_out"] is WITHHELD
    full = viewer("report.finance", "audit.read", "cash.full")
    own = read(
        full,
        "cash-flow",
        {"from": "2026-11-01", "view": "transactions", "account": str(world.cash.till.pk)},
    )
    assert "transfer" in cells(own, "what") and 777 in cells(own, "cash_out")  # the holder sees it
    assert sum(cells(own, "cash_in")) - sum(cells(own, "cash_out")) == 1_223


# --- R4: the Money page reads one snapshot --------------------------------------------------------


def test_the_money_page_reads_all_its_cards_in_one_snapshot(
    client_for: Callable[..., Client], frozen_clock: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    frozen_clock.current = day(11, 10)
    calls = []
    original = registry.run_many

    def counting(authority: Any, jobs: Any) -> Any:
        jobs = list(jobs)
        calls.append([metric.key for metric, _ in jobs])
        return original(authority, jobs)

    monkeypatch.setattr(registry, "run_many", counting)
    response = client_for("report.finance").get("/overview/money/")
    assert response.status_code == 200
    assert len(calls) == 1 and {"cash-variance", "cash-flow", "supplier-payable"} <= set(calls[0])


# --- R5: a filter that is echoed is a filter that was applied -------------------------------------


def test_the_account_and_category_filters_narrow_the_summaries_they_are_echoed_on(
    supplier_world: SupplierWorld, viewer: Callable[..., Any], frozen_clock: Any
) -> None:
    world = supplier_world
    at(world, day(11, 3))
    world.fund(2_000)
    for category, amount in ((world.cash.utilities, 50), (world.cash.cleaning, 30)):
        cash.post_expense(
            world.cash.ctx(),
            key=uuid.uuid4(),
            expense=cash.ExpenseInput(category_id=category.pk, payee="SYN P", amount=lcu(amount)),
        )
    frozen_clock.current = day(11, 10)
    seeing = viewer("report.finance")
    flow = read(seeing, "cash-flow", {"from": "2026-11-01", "account": str(world.cash.bank.pk)})
    assert cells(flow, "account") == [world.cash.bank.account.name]
    assert flow.applied_filters["account"] == str(world.cash.bank.pk)
    expense = read(
        seeing, "operating-expense", {"from": "2026-11-01", "category": str(world.cash.cleaning.pk)}
    )
    assert cells(expense, "amount") == [30] and expense.figures[0].value == 30


# --- R6, R9, R12 and the leading-space formula ----------------------------------------------------


def test_an_export_takes_no_page_cursor_or_page_size(client_for: Callable[..., Client]) -> None:
    client = client_for("report.stock", "data.export")
    for query in ({"cursor": "abc"}, {"page_size": "2"}):
        response = client.post("/history/export/", {"metric": "on-hand", **query})
        assert response.status_code == 422, query


def test_from_is_only_a_name_for_a_period_report(
    client_for: Callable[..., Client], frozen_clock: Any
) -> None:
    frozen_clock.current = day(11, 10)
    client = client_for("report.stock", "report.finance")
    query = {"from": "2026-11-01", "format": "json"}
    assert client.get("/reports/on-hand/", query).status_code == 422
    assert client.get("/reports/cash-flow/", query).status_code == 200


def test_an_anonymous_json_export_is_refused_with_401_not_a_redirect() -> None:
    anonymous = Client()
    assert anonymous.get("/history/export/", {"format": "json"}).status_code == 401
    assert anonymous.get("/history/export/").status_code == 302


@pytest.mark.parametrize("value", [" =1", "  +1", "\n=1", " \t@x", "\u00a0-1"])
def test_a_formula_hidden_behind_leading_space_is_made_literal_too(value: str) -> None:
    assert exports.csv_safe(value).startswith("'")


# --- R7, R8 and R10: the cutoff on set-asides, transferred layers and passed deadlines ------------


def test_a_count_set_aside_after_the_cutoff_still_counts_in_the_earlier_report(
    count_world: Any, viewer: Callable[..., Any], frozen_clock: Any
) -> None:
    from clinic.reconciliation.models import Count, CountSetAside

    w = count_world
    w.receive(w.batch_a, "10")
    count = w.count({w.batch_a: "10"})
    frozen_clock.current = day(11, 9)
    CountSetAside.objects.create(
        count=Count.objects.get(pk=count.pk),
        reason="SYN mistaken",
        set_by=w.reviewer,
        set_at=day(11, 9),
    )
    frozen_clock.current = day(11, 10)
    seeing = viewer("report.stock", name="syn-setaside-viewer", at=day(11, 1))
    early = read(seeing, "last-count", {"as_of": "2026-11-05"})
    row = next(r for r in early.rows if r.cells["item"] == str(w.item))
    assert row.cells["status"] != "Never counted"  # it was a standing count on 5 November
    later = read(seeing, "last-count", {"as_of": "2026-11-10"})
    row = next(r for r in later.rows if r.cells["item"] == str(w.item))
    assert row.cells["status"] == "Never counted"  # set aside by then


def test_stock_moved_to_hold_keeps_the_cost_of_the_receipt_it_came_from(
    supplier_world: SupplierWorld, viewer: Callable[..., Any], frozen_clock: Any
) -> None:
    world = supplier_world
    at(world, day(11, 3))
    line = world.receive("100")
    layer = suppliers.receipt_layer(line)
    assert layer is not None
    post_reference(
        context_for(world.keeper, day(11, 3)),
        uuid.uuid4(),
        move=Move(layer.batch, world.pharmacy, _hold(), "30"),
        capability="stock.adjust",
    )
    at(world, day(11, 4))
    invoice_part(world, line, 1_000, "100", "SYN-INV-X")
    frozen_clock.current = day(11, 10)
    report = read(viewer("report.finance"), "valuation", {})
    row = next(r for r in report.rows if r.cells["item"] == str(world.item))
    assert row.cells["value"] == 1_000 and row.cells["coverage"] == "Complete"  # 70 + 30 at 10.00
    assert report.unknown_count == 0


def _hold() -> Any:
    from clinic.inventory import services as inventory

    return inventory.hold_location()


def test_stock_whose_confirmed_return_deadline_has_passed_is_counted_not_dropped(
    supplier_world: SupplierWorld, viewer: Callable[..., Any], frozen_clock: Any
) -> None:
    from clinic.identity.permissions import Authority

    world = supplier_world
    at(world, day(11, 3))
    world.receive("100", delivery_date=date(2026, 11, 2))
    orders.record_return_policy(
        Authority(world.cash.poster, mfa_verified=True, at=day(11, 3)),
        world.supplier,
        status="confirmed",
        effective_from=date(2026, 11, 1),
        duration_days=30,
        evidence="SYN letter",
    )
    frozen_clock.current = day(12, 10)
    report = read(viewer("report.stock"), "return-deadlines", {})
    assert report.rows == [] and report.figures[0].value == 0
    assert report.excluded_count == 1 and "already passed" in report.excluded_note


def test_the_pay_refusal_is_recorded_only_for_a_person_who_may_read_pay(
    client_for: Callable[..., Client],
) -> None:
    from clinic.identity.models import IdentityEvent

    client_for("report.finance", "data.export").post("/history/export/", {"metric": "payroll"})
    assert not IdentityEvent.objects.filter(action="export.refused").exists()
    client_for("payroll.read", "data.export").post("/history/export/", {"metric": "payroll"})
    assert IdentityEvent.objects.filter(action="export.refused").count() == 1


def test_the_forbidden_metric_still_names_a_clinic_error_code(viewer: Callable[..., Any]) -> None:
    with pytest.raises(ClinicError) as raised:
        read(viewer("report.stock"), "payroll", {})
    assert raised.value.code is ErrorCode.FORBIDDEN
