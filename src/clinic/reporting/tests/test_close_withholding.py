"""D09-25 (S07 review finding 1 and 2): S09's close variances of a touched till are withheld.

The same pay-size world as S07's attack (``clinic.finance.tests.test_money_withholding``): the
till funds the salary account, the salary account sends part back with a transfer recorded after
a physical count that already held it, and the attacker, without ``cash.full``, records a close
of the till with a typed count of zero. Every S09 money surface is then read: the reports as a
page, as JSON by query and by ``Accept`` header, as an export file, with every one-day window and
spans; the cash-flow lines; the open items; the Money overview card. No salary amount, till
balance or till close figure may appear, nor the difference of any two numbers shown.
"""

from __future__ import annotations

import itertools
import uuid
from collections.abc import Callable
from datetime import date
from typing import Any

import pytest
from django.test import Client

from clinic.finance import cash, reports
from clinic.finance.models import Expense
from clinic.finance.tests.test_money_withholding import (
    DAYS,
    HIDDEN_ON_TILL,
    OPEN_DUE,
    RETURNED,
    Funded,
    attack,
    funded,
    numbers,
    read_history,
    secrets,
)
from clinic.identity.testing import Clock
from clinic.operations.testing import context_for, lcu
from clinic.reporting.envelope import NOTHING, WITHHELD
from clinic.reporting.testing import day, read
from clinic.ui.forest import ROLE as FOREST_ROLE

pytestmark = pytest.mark.django_db

__all__ = ["funded"]  # the attack world fixture

PERSONAS = {
    # the export needs data.export, which the finance operator's bundle does not hold
    "finance_operator+export": sorted(
        FOREST_ROLE["finance_operator"].capabilities | {"data.export"}
    ),
    "doctor_reviewer": sorted(FOREST_ROLE["doctor_reviewer"].capabilities),
}
WINDOWS: list[dict[str, str]] = [
    {},
    *({"from": d.isoformat(), "as_of": d.isoformat()} for d in DAYS),
    *(
        {"from": f"2026-11-{a:02d}", "as_of": f"2026-11-{b:02d}"}
        for a, b in [(3, 4), (4, 5), (3, 5), (5, 10), (1, 10)]
    ),
]


def surfaces(world: Funded) -> list[tuple[str, dict[str, str]]]:
    asked: list[tuple[str, dict[str, str]]] = []
    for window in WINDOWS:
        asked.append(("cash-variance", {**window, "view": "summary"}))
        for account in ({}, {"account": str(world.till.pk)}):
            for view in ("summary", "transactions"):
                asked.append(("cash-flow", {**window, **account, "view": view}))
    asked.append(("money-open-items", {"view": "summary"}))
    return asked


@pytest.mark.parametrize("persona", sorted(PERSONAS))
def test_no_s09_money_surface_gives_a_touched_tills_close_amounts_away(
    funded: Funded, client_for: Callable[..., Client], frozen_clock: Clock, persona: str
) -> None:
    capabilities = PERSONAS[persona]
    assert "cash.full" not in capabilities
    client = client_for(*capabilities)
    # the S07 attack's moves: a full correction of a close counted at the visible sum, an
    # expense paid from the salary account, a reviewed close counted at zero
    moves = attack(client, funded, frozen_clock)
    tokens = funded.tokens
    shown: set[int] = set(moves.typed)  # the counts the person typed
    for metric, query in surfaces(funded):
        for response in (
            client.get(f"/reports/{metric}/", {**query, "format": "json"}),
            client.get(f"/reports/{metric}/", query, HTTP_ACCEPT="application/json"),
            client.get(f"/reports/{metric}/", query),
            client.post("/history/export/", {"metric": metric, **query}),
        ):
            assert response.status_code == 200, (metric, query, response.status_code)
            values = numbers(response.content.decode())
            assert not values & tokens, (persona, metric, query, sorted(values & tokens))
            shown |= values
    for page in ("/overview/", "/overview/money/"):
        response = client.get(page)
        assert response.status_code == 200, page
        values = numbers(response.content.decode())
        assert not values & tokens, (persona, page, sorted(values & tokens))
        shown |= values
    for where, values in read_history(client, moves).items():  # gate W6: History too
        assert not values & tokens, (persona, where, sorted(values & tokens))
        shown |= values
    secret = secrets(funded, moves)  # less the figures from before the first hidden line
    assert {RETURNED, -HIDDEN_ON_TILL} <= secret
    differences = {abs(a - b) for a, b in itertools.combinations(sorted(shown), 2)}
    assert not differences & secret, (persona, sorted(differences & secret))


def test_a_touched_tills_close_amounts_are_withheld_and_the_banks_kept(
    funded: Funded, viewer: Callable[..., Any]
) -> None:
    seeing = viewer(*PERSONAS["doctor_reviewer"])
    report = read(seeing, "cash-variance", {"from": "2026-11-01", "as_of": "2026-11-10"})
    till = [r for r in report.rows if r.cells["account"] == funded.till.account.name]
    bank = [r for r in report.rows if r.cells["account"] == funded.bank.account.name]
    assert till and all(
        r.cells["expected"] is WITHHELD
        and r.cells["counted"] is WITHHELD
        and r.cells["variance"] is WITHHELD
        and "left to correct" not in str(r.cells["status"])
        for r in till
    )
    [bank_row] = bank  # an untouched account keeps its close figures
    assert (bank_row.cells["expected"], bank_row.cells["variance"]) == (
        funded.closes["bank_7"].expected_minor,
        0,
    )
    assert report.figures[0].value is WITHHELD and report.coverage == "incomplete"
    items = {r.cells["what"]: r.cells for r in read(seeing, "money-open-items", {}).rows}
    assert items["Cash closes awaiting review"]["count"] == 2  # the till and the bank, 7 November
    assert items["Cash closes awaiting review"]["amount"] is WITHHELD


def test_a_cash_full_holder_sees_the_variances(
    funded: Funded, viewer: Callable[..., Any], client_for: Callable[..., Client]
) -> None:
    full = viewer("report.finance", "cash.full")
    report = read(full, "cash-variance", {"from": "2026-11-01", "as_of": "2026-11-10"})
    variances = {r.cells["variance"] for r in report.rows}
    assert RETURNED + 40 in variances and WITHHELD not in variances
    assert report.withheld_count == 0
    items = {r.cells["what"]: r.cells for r in read(full, "money-open-items", {}).rows}
    # the till's 7 November close (-9), the salary account's (-13) and the bank's (0)
    awaiting = items["Cash closes awaiting review"]
    assert (awaiting["count"], awaiting["amount"]) == (3, -22)
    page = client_for("report.finance", "cash.full").get(
        "/reports/cash-variance/", {"from": "2026-11-01", "format": "json"}
    )
    assert RETURNED + 40 in numbers(page.content.decode())


def _close_counts(authority: Any) -> tuple[int, int, Any, Any, Any]:
    summary = reports.money_summary(authority, date(2026, 11, 1), date(2026, 11, 10))
    items = {r.cells["what"]: r.cells for r in read(authority, "money-open-items", {}).rows}
    left = items["Reviewed closes with a difference left to correct"]
    held = items.get("Reviewed closes whose amounts are withheld", {"count": None, "amount": None})
    return (
        summary.to_correct_count,
        summary.reviewed_withheld_count,
        (left["count"], left["amount"]),
        (held["count"], held["amount"]),
        summary.to_correct_total,
    )


def test_whether_a_withheld_close_has_a_remainder_is_not_counted(
    funded: Funded,
    client_for: Callable[..., Client],
    viewer: Callable[..., Any],
    frozen_clock: Clock,
) -> None:
    """Gate W3: the persona's own close counted at zero, reviewed, leaves the whole recorded
    cash to correct; corrected in full it leaves nothing. Neither the Money page's counts nor
    S09's open items tell the two apart: such a close is counted on its own line."""
    attack(client_for(*PERSONAS["doctor_reviewer"]), funded, frozen_clock)
    seeing = viewer(*PERSONAS["doctor_reviewer"])
    zero = funded.closes["typed_10"]
    assert cash.correctable(zero) == zero.variance_minor < 0
    before = _close_counts(seeing)
    assert before == (0, 1, (0, NOTHING), (1, WITHHELD), 0)
    cash.correct_cash(
        context_for(funded.pay.cash.reviewer, day(11, 10, 15)),
        key=uuid.uuid4(),
        close_id=zero.pk,
        amount=lcu(-zero.variance_minor),  # a lowering correction, by its size
        reason="SYN counted again",
        source="SYN-SHEET-2",
        expected_remaining=zero.variance_minor,
    )
    assert cash.correctable(zero) == 0
    assert _close_counts(seeing) == before
    # a holder of cash.full still sees the remainder and its amount (none left now)
    full = viewer("report.finance", "cash.full", "cash.close")
    assert _close_counts(full)[0] == 0
    assert _close_counts(full)[3] == (None, None)  # no withheld line for them
    funded.closes["typed_10"].refresh_from_db()


def test_an_expense_paid_from_the_salary_account_leaves_the_open_list_today(
    funded: Funded, viewer: Callable[..., Any]
) -> None:
    """Gate W2, recorded, not fixed (D07-28 (5)): an open expense paid in full from the salary
    account leaves the open list, so the open counts fall by one and a reader who saw its due
    learns that the salary account paid that amount. Hiding it would hide the expense list
    itself; the source refusal (a salary-paying account pays pay only) waits for the owner under
    Q-03. This test pins today's behaviour so that a change is deliberate."""
    seeing = viewer(*PERSONAS["finance_operator+export"])

    def open_counts() -> tuple[int, int]:
        summary = reports.money_summary(seeing, date(2026, 11, 1), date(2026, 11, 10))
        items = {r.cells["what"]: r.cells for r in read(seeing, "money-open-items", {}).rows}
        return summary.expenses_open_count, items["Expenses awaiting payment"]["count"]

    expense = Expense.objects.get(amount_minor=OPEN_DUE)
    assert (expense, OPEN_DUE) in reports.open_expenses(seeing)
    before = open_counts()
    cash.pay_expense(
        funded.pay.cash.ctx(at=day(11, 10, 10)),
        key=uuid.uuid4(),
        expense_id=expense.pk,
        cash_account_id=funded.salary.pk,
        amount=lcu(OPEN_DUE),
    )
    assert expense not in [e for e, _ in reports.open_expenses(seeing)]
    assert open_counts() == (before[0] - 1, before[1] - 1)
