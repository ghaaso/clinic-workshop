"""Query follow-up of S11 N1: the set-based reads give exactly what the per-row reads gave.

The per-row reads they replaced are kept here, copied from the code before the change, as the
reference (the functions that still exist, such as ``cash.latest_close``, ``reports.late_change``,
``reports.shown_position`` and ``accruals.figures``, are called directly). Both are run on the
synthetic volume world (``volume_testing``: open, partly paid and reversed expenses, one paid in
part from the salary account; receipts unclassified, classified, reversed; transfers funding the
salary account; closes reviewed, corrected, replaced and awaiting review; a reversed
classification and a reversed correction; staff pay) for every persona, every date window and an
empty case, and must agree in every value, withheld or not, and in order.
"""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from clinic.finance import cash, reports, supplier_money
from clinic.finance.models import (
    Allocation,
    CashAccount,
    CashClose,
    CashCorrection,
    CashReceipt,
    CashTransfer,
    Expense,
    ExpenseCategory,
    JournalLine,
    Payment,
    ReceiptClassification,
    SupplierRefund,
)
from clinic.finance.reports import live_as_of
from clinic.finance.testing import make_person
from clinic.identity.permissions import Authority
from clinic.operations.models import PostedDocument
from clinic.operations.reversal import reverse_document
from clinic.operations.testing import context_for, lcu, random_tag
from clinic.people import accruals
from clinic.purchasing.models import ReturnPolicyVersion, Supplier
from clinic.reporting import envelope as env
from clinic.reporting import old_metrics_testing as old_money_metrics
from clinic.reporting import registry
from clinic.reporting.metrics import money as money_metrics
from clinic.reporting.volume_testing import (
    PERSONAS,
    START,
    Moment,
    VolumeWorld,
    add_bulk,
    add_unit,
    build_volume_world,
)
from clinic.shared import clock
from clinic.shared.errors import ClinicError

pytestmark = pytest.mark.django_db


# --- the per-row reads before the change (reference copies) ------------------------------------


def _old_sum(rows: Any, field: str) -> int:
    return reports._sum(rows, field)


def _old_paid_from_hidden(authority: Authority, expense: Expense) -> bool:
    settlements = Allocation.objects.filter(obligation_id=expense.obligation_id).values(
        "settlement_id"
    )
    return any(
        not cash.may_see(authority, payment.cash_account)
        for payment in Payment.objects.filter(settlement_id__in=settlements).select_related(
            "cash_account"
        )
    )


def _old_open_expenses(authority: Authority) -> list[tuple[Expense, int | None]]:
    rows: list[tuple[Expense, int | None]] = []
    reversed_ids = PostedDocument.objects.filter(reversal_of__isnull=False).values("reversal_of_id")
    expenses = (
        Expense.objects.exclude(document_id__in=reversed_ids)
        .select_related("payee", "category", "document", "obligation")
        .order_by("document__posting_date", "document__number")
    )
    for expense in expenses:
        due = expense.amount_minor - _old_sum(
            Allocation.objects.filter(obligation_id=expense.obligation_id), "amount_minor"
        )
        if due > 0:
            rows.append((expense, None if _old_paid_from_hidden(authority, expense) else due))
    return rows


def _old_unclassified(authority: Authority) -> list[CashReceipt]:
    reversed_ids = PostedDocument.objects.filter(reversal_of__isnull=False).values("reversal_of_id")
    receipts = (
        CashReceipt.objects.filter(classification="unclassified")
        .exclude(document_id__in=reversed_ids)
        .select_related("cash_account__account", "document")
        .order_by("document__posting_date", "document__number")
    )
    return [
        r
        for r in receipts
        if cash.may_see(authority, r.cash_account) and cash.current_class(r) != "sales"
    ]


def _old_latest(authority: Authority) -> list[tuple[CashAccount, CashClose | None]]:
    return [
        (account, cash.latest_close(account))
        for account in reports.visible_cash_accounts(authority, active_only=False)
    ]


def _old_closes(authority: Authority) -> dict[str, list[Any]]:
    held = reports.withholding(authority)
    to_correct, withheld, awaiting = [], [], []
    for account, latest in _old_latest(authority):
        if latest is None:
            continue
        done = reports.reviewed(latest) is not None
        if not held.mixed(account) and done and reports.uncorrected(latest) != 0:
            to_correct.append(latest.pk)
        if held.mixed(account) and done:
            withheld.append(latest.pk)
        if not done:
            awaiting.append(latest)
    return {
        "to_correct": to_correct,
        "withheld": withheld,
        "awaiting": [c.pk for c in sorted(awaiting, key=lambda c: c.cutoff_date)],
    }


def _old_close_total(held: reports.Withholding, closes: list[CashClose]) -> Any:
    if any(held.mixed(close.cash_account) for close in closes):
        return reports.WITHHELD
    return sum(reports.uncorrected(close) for close in closes)


def _old_receipt_rows(as_of: date) -> tuple[int, int]:
    receipts = live_as_of(CashReceipt.objects.all(), as_of)
    classifications = live_as_of(ReceiptClassification.objects.all(), as_of)
    classified_ids = set(classifications.values_list("receipt_id", flat=True))
    unclassified = sales = 0
    for receipt in receipts:
        if receipt.classification == "sales" or receipt.pk in classified_ids:
            sales += receipt.amount_minor
        else:
            unclassified += receipt.amount_minor
    return unclassified, sales


def _old_cash_records(account: CashAccount, as_of: date) -> int:
    def total(rows: Any) -> int:
        return _old_sum(live_as_of(rows, as_of), "amount_minor")

    return (
        total(CashReceipt.objects.filter(cash_account=account))
        - total(Payment.objects.filter(cash_account=account))
        + total(CashTransfer.objects.filter(target=account))
        - total(CashTransfer.objects.filter(source=account))
        + total(CashCorrection.objects.filter(cash_account=account))
        + total(SupplierRefund.objects.filter(cash_account=account))
    )


def _old_reconciliation(authority: Authority, as_of: date) -> list[tuple[Any, ...]]:
    """The cash-account rows of ``control_reconciliation`` as the old code built them, and the
    two receipt totals (the control rows read nothing else that changed)."""
    held = reports.withholding(authority)
    rows: list[tuple[Any, ...]] = [("receipts", *_old_receipt_rows(as_of))]
    for account in reports.visible_cash_accounts(authority, active_only=False):
        lines = JournalLine.objects.filter(
            account_id=account.account_id, journal__posting_date__lte=as_of
        )
        journal, records = reports._net(lines), _old_cash_records(account, as_of)
        if held.mixed(account):
            rows.append(
                (account.account.name, reports.WITHHELD, reports.WITHHELD, journal != records)
            )
        else:
            rows.append((account.account.name, journal, records, False))
    return rows


# --- the world --------------------------------------------------------------------------------


@pytest.fixture
def volume(monkeypatch: pytest.MonkeyPatch) -> VolumeWorld:
    moment = Moment(START)
    monkeypatch.setattr(clock, "now", moment.now)
    world = build_volume_world(moment)
    for _ in range(3):
        add_unit(world)
    add_bulk(world, 30)
    poster = world.ctx()
    # a reversed classification (its receipt is unclassified again) and a reversed correction
    classified = ReceiptClassification.objects.order_by("document__posted_at").first()
    corrected = CashCorrection.objects.order_by("document__posted_at").first()
    assert classified is not None and corrected is not None
    reverse_document(poster, key=uuid.uuid4(), document_id=classified.document_id, reason="SYN no")
    reverse_document(
        context_for(world.pay.cash.reviewer, moment.now()),
        key=uuid.uuid4(),
        document_id=corrected.document_id,
        reason="SYN wrong slip",
    )
    moment.advance(days=1)
    return world


def _viewers(world: VolumeWorld) -> dict[str, Authority]:
    at = world.moment.now()
    return {
        name: Authority(
            make_person(f"syn-ref-{name}-{random_tag(6)}", caps, at), mfa_verified=True, at=at
        )
        for name, caps in PERSONAS.items()
    }


def _dates(world: VolumeWorld) -> list[date]:
    first, last = START.date(), world.moment.now().date()
    middle = first + (last - first) / 2
    return [first - timedelta(days=30), first, middle, last, last + timedelta(days=30)]


def test_the_open_expenses_and_unclassified_receipts_are_the_same(volume: VolumeWorld) -> None:
    for name, viewer in _viewers(volume).items():
        new = [(e.pk, due) for e, due in reports.open_expenses(viewer)]
        old = [(e.pk, due) for e, due in _old_open_expenses(viewer)]
        assert new == old, name
        assert any(due is None for _, due in new) == (name != "full"), name
        assert [r.pk for r in reports.unclassified_receipts(viewer)] == [
            r.pk for r in _old_unclassified(viewer)
        ], name


def test_the_latest_closes_and_their_totals_are_the_same(volume: VolumeWorld) -> None:
    for name, viewer in _viewers(volume).items():
        held = reports.withholding(viewer)
        found = reports.latest_closes(viewer)
        assert [(a.pk, c.pk if c else None) for a, c in found.each()] == [
            (a.pk, c.pk if c else None) for a, c in _old_latest(viewer)
        ], name
        old = _old_closes(viewer)
        to_correct = reports.closes_to_correct(viewer, held, found)
        awaiting = reports.closes_awaiting_review(viewer, found)
        assert [c.pk for c in to_correct] == old["to_correct"], name
        assert [c.pk for c in reports.reviewed_withheld_closes(viewer, held, found)] == old[
            "withheld"
        ], name
        assert [c.pk for c in awaiting] == old["awaiting"], name
        for closes in (to_correct, awaiting, []):
            assert reports.close_total(held, closes) == _old_close_total(held, closes), name
        # the defaults (no reading passed in) give the same lists
        assert reports.closes_to_correct(viewer) == to_correct, name
        assert reports.closes_awaiting_review(viewer) == awaiting, name


def test_every_close_reads_the_same_in_a_list(volume: VolumeWorld) -> None:
    closes = list(CashClose.objects.select_related("cash_account__account", "document"))
    assert len(closes) > 6
    ids = [c.pk for c in closes]
    assert reports.corrected_by_close(ids) == {c.pk: cash.corrected_so_far(c) for c in closes}
    assert reports.reviewed_ids(ids) == {c.pk for c in closes if reports.reviewed(c) is not None}
    assert reports.late_changes(closes) == {c.pk: reports.late_change(c) for c in closes}
    accounts = {c.cash_account_id for c in closes}
    assert reports.latest_of_accounts(accounts) == {
        a.pk: latest.pk
        for a in CashAccount.objects.filter(pk__in=accounts)
        if (latest := cash.latest_close(a)) is not None
    }
    assert reports.corrected_by_close([]) == {} and reports.late_changes([]) == {}


def test_the_positions_are_the_same_in_every_window(volume: VolumeWorld) -> None:
    dates = _dates(volume)
    for name, viewer in _viewers(volume).items():
        held = reports.withholding(viewer)
        accounts = reports.visible_cash_accounts(viewer, active_only=False)
        for start in dates:
            for end in dates:
                if end < start:
                    continue
                assert reports.shown_positions(held, accounts, start, end) == [
                    reports.shown_position(held, a, start, end) for a in accounts
                ], (name, start, end)
        assert reports.shown_positions(held, [], dates[0], dates[-1]) == []


def test_the_reconciliation_is_the_same_on_every_date(volume: VolumeWorld) -> None:
    for name, viewer in _viewers(volume).items():
        for as_of in _dates(volume):
            assert reports._receipt_rows(as_of) == _old_receipt_rows(as_of)
            rows = reports.control_reconciliation(viewer, as_of)
            old = _old_reconciliation(viewer, as_of)
            cash_rows = rows[-(len(old) - 1) :] if len(old) > 1 else []
            assert [(r.name, r.journal, r.records, r.withheld_differs) for r in cash_rows] == old[
                1:
            ], (name, as_of)


def test_the_pay_figures_are_the_same(volume: VolumeWorld) -> None:
    pay = volume.pay
    # a correction, a reversed accrual and a draft among the staff records
    from clinic.people.testing import accrue, correct

    corrected = accrue(pay, 52_000, source=f"SYN-PAYSHEET-C-{random_tag(6)}")
    correct(pay, corrected, 48_000)
    volume.moment.current = max(volume.moment.current, datetime(2026, 11, 2, 9, tzinfo=UTC))
    pay.at = volume.moment.now()  # the November period has started
    reversed_one = accrue(
        pay, 11_000, source=f"SYN-PAYSHEET-R-{random_tag(6)}", period=pay.november
    )
    assert reversed_one.posted_document_id is not None
    reviewer = make_person(
        f"syn-pay-reviewer-{random_tag(6)}",
        ["payroll.read", "payroll.approve", "audit.read"],
        volume.moment.now(),
    )
    reverse_document(
        context_for(reviewer, volume.moment.now()),
        key=uuid.uuid4(),
        document_id=reversed_one.posted_document_id,
        reason="SYN entered twice",
    )
    found = money_metrics._pay_figures()
    assert len(found) >= 5
    assert [(o.pk, fig) for o, fig in found] == [
        (o.pk, accruals.figures(o)) for o in accruals.originals().select_related("employee")
    ]
    assert any(not fig.standing for _, fig in found)


# --- the S09 money metrics and return deadlines against their copies before the change ---------


def _report_reading(report: Any) -> tuple[Any, ...]:
    """Everything a report says, as the page, the JSON form and the export would show it."""
    return (
        env.to_json(report),
        [(row.key, row.link, sorted(row.cells.items(), key=str)) for row in report.rows],
        report.notes,
        report.detail_links,
        report.empty_text,
        report.withheld_note,
        report.unknown_note,
        report.excluded_note,
        report.partial,
        report.total_rows,
        report.next_cursor,
    )


def _run(build: Any, viewer: Authority, metric: Any, params: env.Params) -> Any:
    try:
        return _report_reading(build(viewer, params, metric, START))
    except ClinicError as error:  # a refusal must be the same refusal
        return ("refused", error.code, str(error))


OLD_BUILDS = {
    "supplier-payable": old_money_metrics.build_supplier_position,
    "cash-flow": old_money_metrics.build_cash_flow,
    "cash-variance": old_money_metrics.build_cash_variance,
    "operating-expense": old_money_metrics.build_operating_expense,
    "return-deadlines": old_money_metrics.build_return_deadlines,
}


def _filters(world: VolumeWorld, key: str) -> list[dict[str, Any]]:
    """No filter, and the filters that pick what the withholding branches touch."""
    paid = ExpenseCategory.objects.get(code=f"SYN-VOL-CAT-{world.tag}-1")  # the salary paid it
    first = Supplier.objects.get(name=f"SYN Volume Supplier {world.tag}-1")
    options: dict[str, list[dict[str, Any]]] = {
        "supplier-payable": [{}, {"supplier": str(first.pk)}],
        "cash-flow": [
            {},
            {"account": str(world.pay.cash.till.pk)},  # funds the salary account: touched
            {"account": str(world.pay.cash.bank.pk)},
            {"account": str(world.pay.salary.pk)},
        ],
        "cash-variance": [{}],
        "operating-expense": [
            {},
            {"category": str(paid.pk)},
            {"category": str(world.pay.cash.cleaning.pk)},
            {"category": money_metrics.UNCATEGORISED},
        ],
        "return-deadlines": [{}, {"within_days": 365}],
    }
    return options[key]


@pytest.mark.parametrize("key", sorted(OLD_BUILDS))
def test_the_s09_metric_reads_the_same_as_before(volume: VolumeWorld, key: str) -> None:
    """Every persona, the five dates, every window, both views, the filters and a second page
    of each list: the report reads the same as the copy of the code before the change."""
    metric = registry.get(key)
    assert metric is not None
    defaults = {p.name: p.default for p in metric.params if p.default is not None}
    dates = _dates(volume)
    seen_withheld: set[str] = set()
    compared = 0
    for name, viewer in _viewers(volume).items():
        for as_of in dates:
            starts = [None, START.date(), dates[2]] if metric.flow else [None]
            views = ["summary", "transactions"] if metric.transactions else ["summary"]
            for start in starts:
                if start is not None and start > as_of:
                    continue
                for view in views:
                    for chosen in _filters(volume, key):
                        params = env.Params(
                            as_of=as_of, start=start, view=view, filters={**defaults, **chosen}
                        )
                        new = _run(metric.build, viewer, metric, params)
                        assert new == _run(OLD_BUILDS[key], viewer, metric, params), (
                            name, as_of, start, view, chosen,
                        )  # fmt: skip
                        compared += 1
                        if new[0] != "refused" and new[0]["withheld_count"]:
                            seen_withheld.add(name)
                        if view != "transactions" or new[0] == "refused" or as_of != dates[3]:
                            continue
                        # the second page of the list, when there is one
                        small = replace(params, page_size=3)
                        first = metric.build(viewer, small, metric, START)
                        if first.next_cursor:
                            following = replace(small, cursor=first.next_cursor)
                            assert _run(metric.build, viewer, metric, following) == _run(
                                OLD_BUILDS[key], viewer, metric, following
                            ), (name, "page 2", start, chosen)
                            compared += 1
    assert compared > 20
    # the withholding branches ran wherever today's services can make them run; the supplier
    # position's and operating expense's cannot (test_no_supplier_or_expense_line_is_ever_hidden)
    if key in {"cash-flow", "cash-variance"}:
        assert seen_withheld == {"cashier", "finance", "doctor", "payroll"}, seen_withheld
    else:
        assert seen_withheld == set(), seen_withheld


def test_the_return_deadlines_meet_every_kind_of_policy(volume: VolumeWorld) -> None:
    metric = registry.get("return-deadlines")
    assert metric is not None
    viewer = _viewers(volume)["doctor"]
    params = env.Params(as_of=volume.moment.now().date(), filters={"within_days": 365})
    report = metric.build(viewer, params, metric, START)
    statuses = {row.cells["status"] for row in report.rows}
    days = {row.cells["days_left"] for row in report.rows} - {None}
    assert statuses == {"Return by", "Policy unknown"}, statuses
    assert ReturnPolicyVersion.objects.filter(status="unknown").exists()
    assert len(days) >= 2, days  # the 90-day version and the 60-day one that outranks it


def test_no_supplier_or_expense_line_is_ever_hidden(volume: VolumeWorld) -> None:
    """Why the withholding branches of the supplier position and of operating expense cannot run
    on today's services, so their equivalence there rests on reading the code: a line is hidden
    only in a document a hidden rule names (one that moved a salary-paying account, a ``.salary``
    document, a close, review, correction or classification of such an account, a restricted pay
    opening, a correction of a withheld close) or one that touches a cash account the viewer may
    not see. Supplier money never moves a salary-paying account (``supplier_money`` refuses it,
    below), and an expense paid at once from one posts its payment as a second document, so no
    supplier or operating-expense line is in such a document, here for every persona."""
    for name, viewer in _viewers(volume).items():
        hidden = reports.hidden_line_filter(viewer)
        if hidden is None:
            continue
        lines = JournalLine.objects.filter(hidden)
        assert not lines.filter(account__category="operating_expense").exists(), name
        assert not lines.filter(counterparty_kind="supplier").exists(), name
        assert lines.exists(), name  # the salary account's own lines are hidden
    supplier = Supplier.objects.get(name=f"SYN Volume Supplier {volume.tag}-1")
    with pytest.raises(ClinicError) as refused:
        supplier_money.pay_supplier(
            volume.supply.ctx(), key=uuid.uuid4(), supplier_id=supplier.pk,
            cash_account_id=volume.pay.salary.pk, amount=lcu(1_000), advance=True,
        )  # fmt: skip
    assert "salary-paying" in str(refused.value)
