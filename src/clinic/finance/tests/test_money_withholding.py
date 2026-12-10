"""G07-21 (S09 gate G09-20): S07's money screens withhold what would give salary funding away.

The till funds the salary account with a distinctive amount, at pay size, and the salary account
sends part of it back with a backdated transfer recorded after a close of the till. The finance
operator and the doctor reviewer (the forest bundles exactly, neither holding ``cash.full``)
read every S07 page: the Money page for every one-day period from the 1st to the 10th, the day
before and after the funding, short spans and the whole month; the cash-close list for each
account and every period; every close of the till; the control reconciliation at every ``as_of``;
the expense, receipt, classification and transfer pages. No amount of the salary account and no
balance or close figure of the till may appear, in minor units or as a formatted amount, nor as
the difference of any two numbers the person was shown anywhere. An account that never met a
hidden line keeps every figure, and a holder of ``cash.full`` sees them all.
"""

from __future__ import annotations

import itertools
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from urllib.parse import urlencode

import pytest
from django.test import Client

from clinic.finance import cash, reports
from clinic.finance.models import CashAccount, CashClose, CashCorrection, CashReceipt, Expense
from clinic.identity.testing import Clock
from clinic.operations.testing import context_for, lcu, random_tag
from clinic.people.testing import PayWorld, build_pay_world
from clinic.reporting.testing import client_for, day
from clinic.ui.forest import ROLE as FOREST_ROLE

pytestmark = pytest.mark.django_db

__all__ = ["client_for"]  # the signed-in client fixture

SALES = 3_141_593  # the till's sales receipt on 3 November
BANK_IN = 2_718_281  # received into the bank, which never meets the salary account
UNCLASSIFIED = 161_803  # an unclassified receipt into the till (listed by amount)
POWER = 27_183  # an expense paid from the till
OPEN_DUE = 12_345  # an expense awaiting payment
SHIFT = 222_221  # till to bank, both visible
FUNDING = 1_987_643  # the till's transfer to the salary account, on 4 November
TOP_UP = 404_041  # received into the salary account by a cash.full holder
RETURNED = 333_017  # salary account back to the till, dated 5 November, recorded on the 6th
SIDE_IN = 55_001  # received into a second bank
SIDE_PAID = 31_415  # an expense paid from the second bank
SIDE_FUNDED = 77_003  # salary account to the second bank: a hidden debit only
SALARY_PAID = 6_007  # an expense paid in full from the salary account (gate W2, W6)
HIDDEN_ON_TILL = -FUNDING + RETURNED + 40  # the till's hidden lines, its 40 correction now one
DAYS = [date(2026, 11, d) for d in range(1, 11)]
PERSONAS = {
    "finance_operator": sorted(FOREST_ROLE["finance_operator"].capabilities),
    "doctor_reviewer": sorted(FOREST_ROLE["doctor_reviewer"].capabilities),
}


@dataclass(slots=True)
class Funded:
    pay: PayWorld
    till: CashAccount
    bank: CashAccount
    salary: CashAccount
    side: CashAccount  # touched by a hidden debit only
    closes: dict[str, CashClose]
    unclassified: CashReceipt

    @property
    def tokens(self) -> set[int]:
        """Every amount that would tell salary funding or the salary account's balance: the
        movements, the salary account's balance on every day and its close, the till's balance
        on every day (before and after the funding) and the till's close figures."""
        found = {FUNDING, RETURNED, FUNDING - RETURNED, TOP_UP, FUNDING + TOP_UP, SIDE_FUNDED}
        touched = (self.till, self.salary, self.side)
        for account in touched:
            found.add(cash.recorded_balance(account))
            found |= {cash.recorded_balance(account, through=when) for when in DAYS}
        # every close of a touched account, including any the person recorded themselves
        for close in CashClose.objects.filter(cash_account__in=touched):
            found |= {close.expected_minor, close.counted_minor, close.variance_minor}
            found |= {cash.correctable(close), reports.late_change(close)}
        # and every correction of those closes (gate W1: a full one is the hidden total)
        found |= set(
            CashCorrection.objects.filter(cash_account__in=touched).values_list(
                "amount_minor", flat=True
            )
        )
        return {abs(n) for n in found if abs(n) > 999}


def _at(pay: PayWorld, when: datetime) -> Any:
    pay.cash.at = when
    return pay.cash.ctx()


def _reviewer(pay: PayWorld, when: datetime) -> Any:
    return context_for(pay.cash.reviewer, when)


@pytest.fixture
def funded(frozen_clock: Clock) -> Funded:
    pay = build_pay_world(frozen_clock.now())
    world = pay.cash
    till, bank, salary = world.till, world.bank, pay.salary
    ctx = _at(pay, day(11, 3, 9))
    cash.receive_cash(
        ctx,
        key=uuid.uuid4(),
        cash_account_id=till.pk,
        amount=lcu(SALES),
        reference_source="bill_book",
        reference="SYN-BB-G21-1",
    )
    cash.receive_cash(
        ctx,
        key=uuid.uuid4(),
        cash_account_id=bank.pk,
        amount=lcu(BANK_IN),
        reference_source="bill_book",
        reference="SYN-BB-G21-2",
    )
    cash.receive_cash(ctx, key=uuid.uuid4(), cash_account_id=till.pk, amount=lcu(UNCLASSIFIED))
    cash.post_expense(
        ctx,
        key=uuid.uuid4(),
        pay_from=till.pk,
        expense=cash.ExpenseInput(world.utilities.pk, "SYN Power", lcu(POWER)),
    )
    cash.post_expense(
        ctx,
        key=uuid.uuid4(),
        expense=cash.ExpenseInput(world.cleaning.pk, "SYN Cleaner", lcu(OPEN_DUE)),
    )
    cash.transfer_cash(
        ctx, key=uuid.uuid4(), source_id=till.pk, target_id=bank.pk, amount=lcu(SHIFT)
    )
    side = cash.open_cash_account(
        ctx.authority, code="SYN-G21-SIDE", name="SYN Side bank", kind="bank"
    )
    cash.receive_cash(
        ctx,
        key=uuid.uuid4(),
        cash_account_id=side.pk,
        amount=lcu(SIDE_IN),
        reference_source="bill_book",
        reference="SYN-BB-G21-3",
    )
    cash.post_expense(
        ctx,
        key=uuid.uuid4(),
        pay_from=side.pk,
        expense=cash.ExpenseInput(world.utilities.pk, "SYN Water", lcu(SIDE_PAID)),
    )
    closes: dict[str, CashClose] = {}

    def close(name: str, account: CashAccount, when: datetime, off: int) -> None:
        recorded = cash.recorded_balance(account)
        outcome = cash.record_cash_close(
            _at(pay, when),
            key=uuid.uuid4(),
            cash_account_id=account.pk,
            cutoff_date=when.date(),
            counted=lcu(recorded + off),
            evidence="SYN sheet",
        )
        closes[name] = CashClose.objects.get(document_id=outcome.document_id)

    close("till_3", till, day(11, 3, 15), -50)
    ctx = _at(pay, day(11, 4, 9))
    cash.transfer_cash(
        ctx, key=uuid.uuid4(), source_id=till.pk, target_id=salary.pk, amount=lcu(FUNDING)
    )
    cash.receive_cash(ctx, key=uuid.uuid4(), cash_account_id=salary.pk, amount=lcu(TOP_UP))
    cash.transfer_cash(
        ctx, key=uuid.uuid4(), source_id=salary.pk, target_id=side.pk, amount=lcu(SIDE_FUNDED)
    )
    close("salary", salary, day(11, 4, 15), -13)
    # the count is physical: the 333,017 returned that day is already in the drawer, but its
    # transfer is recorded on the 6th, after this close (review finding 2: the variance holds it)
    close("till_5", till, day(11, 5, 12), RETURNED + 40)
    cash.review_cash_close(
        _reviewer(pay, day(11, 5, 13)),
        key=uuid.uuid4(),
        close_id=closes["till_5"].pk,
        note="SYN checked",
    )
    cash.correct_cash(
        _reviewer(pay, day(11, 5, 14)),
        key=uuid.uuid4(),
        close_id=closes["till_5"].pk,
        amount=lcu(40),
        reason="SYN found slip",
        source="SYN-SLIP",
        expected_remaining=RETURNED + 40,
    )
    # dated the 5th (on the close's cutoff), recorded on the 6th: a late entry for that close
    cash.transfer_cash(
        _at(pay, day(11, 6, 9)),
        key=uuid.uuid4(),
        source_id=salary.pk,
        target_id=till.pk,
        amount=lcu(RETURNED),
        transfer_date=date(2026, 11, 5),
        posting_date=date(2026, 11, 5),
    )
    close("till_7", till, day(11, 7, 12), -9)
    close("bank_7", bank, day(11, 7, 13), 0)
    frozen_clock.current = day(11, 10, 9)
    unclassified = CashReceipt.objects.get(amount_minor=UNCLASSIFIED)
    for name in closes:
        closes[name].refresh_from_db()
    return Funded(pay, till, bank, salary, side, closes, unclassified)


@dataclass(slots=True)
class Moves:
    """What the persona did and so knows: the counts typed and the operation keys used."""

    typed: set[int]
    keys: list[str]


def _post_close(client: Client, funded: Funded, cutoff: date, counted: int, moves: Moves) -> str:
    key = str(uuid.uuid4())
    posted = client.post(
        "/money/cash-close/",
        {
            "account": str(funded.till.pk),
            "cutoff_date": cutoff.isoformat(),
            "counted": f"{counted // 100}.{counted % 100:02d}",
            "evidence": "SYN typed",
            "key": key,
        },
    )
    assert posted.status_code == 302, posted.content.decode()[:500]
    moves.typed.add(counted)
    moves.keys.append(key)
    name = f"typed_{cutoff.day}"
    funded.closes[name] = CashClose.objects.get(cash_account=funded.till, cutoff_date=cutoff)
    return name


def attack(client: Client, funded: Funded, clock: Clock) -> Moves:
    """The persona's own moves before reading (review finding 1; gate round 1 of 8c02fc6, W1,
    W2 and W6), the same for S07's and S09's attacks:

    1. a cash.full holder pays an expense in full from the salary account (W2);
    2. the persona sums the till's visible lines and records that sum as the count of an
       8 November close; a colleague reviews it and someone who may see it corrects it in full,
       so the correction's amount is the hidden total (W1);
    3. the persona records a close of the till counted at 0.00, whose variance is the till's
       whole recorded cash, and a colleague reviews it, so the post-review counts and the open
       shortfall are exercised (W6).
    """
    pay, moves = funded.pay, Moves({0}, [])
    ctx = _at(pay, day(11, 8, 9))
    outcome = cash.post_expense(
        ctx,
        key=uuid.uuid4(),
        expense=cash.ExpenseInput(pay.cash.cleaning.pk, "SYN Uniforms", lcu(SALARY_PAID)),
    )
    expense = Expense.objects.get(document_id=outcome.document_id)
    cash.pay_expense(
        ctx,
        key=uuid.uuid4(),
        expense_id=expense.pk,
        cash_account_id=funded.salary.pk,
        amount=lcu(SALARY_PAID),
    )
    clock.current = day(11, 10, 9)
    visible_sum = cash.recorded_balance(funded.till) - HIDDEN_ON_TILL
    full = _post_close(client, funded, date(2026, 11, 8), visible_sum, moves)
    close = funded.closes[full]
    assert close.variance_minor == -HIDDEN_ON_TILL  # the hidden total
    cash.review_cash_close(
        _reviewer(pay, day(11, 10, 10)), key=uuid.uuid4(), close_id=close.pk, note="SYN checked"
    )
    cash.correct_cash(
        _reviewer(pay, day(11, 10, 11)),
        key=uuid.uuid4(),
        close_id=close.pk,
        amount=lcu(-HIDDEN_ON_TILL),
        reason="SYN counted in full",
        source="SYN-SHEET",
        expected_remaining=-HIDDEN_ON_TILL,
    )
    clock.current = day(11, 10, 12)
    zero = _post_close(client, funded, date(2026, 11, 10), 0, moves)
    cash.review_cash_close(
        _reviewer(pay, day(11, 10, 13)),
        key=uuid.uuid4(),
        close_id=funded.closes[zero].pk,
        note="SYN checked",
    )
    assert cash.open_shortfall(funded.till) == cash.recorded_balance(funded.till) > 0
    clock.current = day(11, 10, 14)
    for value in funded.closes.values():
        value.refresh_from_db()
    return moves


def history_pages(moves: Moves) -> list[tuple[str, dict[str, str]]]:
    """History's list for the default and the whole window, every posted document's page
    (refused for those the viewer may not see), and the persona's own operations (W6)."""
    from clinic.operations.models import PostedDocument

    asked: list[tuple[str, dict[str, str]]] = [
        ("/history/", {}),
        ("/history/", {"start": "2026-11-01", "end": "2026-11-10"}),
    ]
    asked += [(f"/history/{pk}/", {}) for pk in PostedDocument.objects.values_list("pk", flat=True)]
    asked += [(f"/operations/{key}/", {}) for key in moves.keys]
    return asked


def numbers(text: str) -> set[int]:
    """Every whole number in a response, as minor units and as a displayed amount (1,234.56),
    after removing identifiers, the CSRF token and the fixtures' synthetic labels with their
    random hex tags (random digits that are not figures; the same list as ``NOT_FIGURES`` in
    reporting/tests/test_gate_round1.py)."""
    text = re.sub(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", " ", text)
    text = re.sub(r'name="csrfmiddlewaretoken" value="[^"]*"', " ", text)
    text = re.sub(r"\b[A-Za-z][A-Za-z0-9]*(?:-[A-Za-z0-9]+)+\b", " ", text)
    text = re.sub(r"\bSYN(?: [A-Za-z]+)+ [0-9a-f]{6,8}\b", " ", text)
    found = {int(n) for n in re.findall(r"(?<![\d.,])-?\d+(?![\d.,]*\d)", text)}
    for shown in re.findall(r"-?\d{1,3}(?:,\d{3})*\.\d{2}", text):
        found.add(int(shown.replace(",", "").replace(".", "")))
    for plain in re.findall(r"(?<![\d.,])-?\d+\.\d{2}(?![\d.,]*\d)", text):  # 19876.43
        found.add(int(plain.replace(".", "")))
    return {abs(n) for n in found}


def _periods() -> list[dict[str, str]]:
    one_day = [{"start": d.isoformat(), "end": d.isoformat()} for d in DAYS]
    spans = [(3, 4), (4, 5), (3, 5), (4, 10), (5, 10), (1, 3), (1, 10)]
    return [
        {},  # the default: this month to today
        *one_day,
        *({"start": f"2026-11-{a:02d}", "end": f"2026-11-{b:02d}"} for a, b in spans),
    ]


def pages(funded: Funded) -> list[tuple[str, dict[str, str]]]:
    """Every S07 page with every period, account and as-of choice the person can make."""
    till, bank, salary = (str(a.pk) for a in (funded.till, funded.bank, funded.salary))
    asked: list[tuple[str, dict[str, str]]] = []
    asked += [("/money/", period) for period in _periods()]
    for account in ("", till, bank, salary):
        scope = {"account": account} if account else {}
        asked += [("/money/cash-close/", {**scope, **period}) for period in _periods()]
        asked += [("/money/expense/", scope), ("/money/receipt/", scope)]
    asked += [
        ("/money/cash-close/", {"close": str(c.pk)})
        for name, c in funded.closes.items()
        if name != "salary"
    ]
    asked += [("/money/reconciliation/", {})]
    asked += [("/money/reconciliation/", {"as_of": d.isoformat()}) for d in DAYS]
    asked += [
        ("/money/transfer/", {}),
        ("/money/receipt/", {"classify": str(funded.unclassified.pk)}),
    ]
    return asked


def read_everything(client: Client, funded: Funded) -> dict[tuple[str, str], set[int]]:
    seen: dict[tuple[str, str], set[int]] = {}
    for address, query in pages(funded):
        response = client.get(address, query)
        assert response.status_code == 200, (address, query, response.status_code)
        seen[(address, repr(sorted(query.items())))] = numbers(response.content.decode())
    return seen


def read_history(client: Client, moves: Moves) -> dict[tuple[str, str], set[int]]:
    """History as the persona may read it: a page they may not open answers 403, and its body
    is scanned all the same; an operation's status page leads to its document, which is read."""
    seen: dict[tuple[str, str], set[int]] = {}
    for address, query in history_pages(moves):
        response = client.get(address, query, follow=True)
        assert response.status_code in {200, 403}, (address, response.status_code)
        seen[(address, repr(sorted(query.items())))] = numbers(response.content.decode())
    return seen


def before_hidden(funded: Funded) -> set[int]:
    """Figures of the till and the side bank from before their first hidden line (4 November):
    their balances and the 3 November close of the till. They hold no hidden amount; they are
    withheld only so that the withholding marks no date (D09-23). Each is a difference of
    numbers a reader is shown: History and S09 list every visible line (the side bank's 55,001
    less 31,415), and the persona's count at the visible sum is the till's 3 November balance,
    so that count less 50 is that close's count."""
    found = {
        cash.recorded_balance(a, through=date(2026, 11, 3)) for a in (funded.till, funded.side)
    }
    early = CashClose.objects.filter(
        cash_account__in=(funded.till, funded.side), cutoff_date__lt=date(2026, 11, 4)
    )
    for close in early:
        found |= {close.expected_minor, close.counted_minor, close.variance_minor}
        found |= {cash.correctable(close), reports.late_change(close)}
    return {abs(n) for n in found}


def secrets(funded: Funded, moves: Moves) -> set[int]:
    """The tokens less what the persona typed and the figures from before the first hidden
    line: after the full correction the till's recorded cash equals the count they typed, which
    tells them nothing unless they know that the correction was full, and no page says so (gate
    W1, W3). Every one of them is still checked as a direct appearance."""
    found = funded.tokens - moves.typed - before_hidden(funded)
    assert {RETURNED, -HIDDEN_ON_TILL, RETURNED + 40} <= found
    return found


@pytest.mark.parametrize("persona", sorted(PERSONAS))
def test_no_s07_page_period_or_as_of_gives_the_salary_funding_away(
    funded: Funded, client_for: Callable[..., Client], frozen_clock: Clock, persona: str
) -> None:
    assert "cash.full" not in PERSONAS[persona]
    client = client_for(*PERSONAS[persona])
    moves = attack(client, funded, frozen_clock)
    tokens = funded.tokens
    assert cash.recorded_balance(funded.till) in tokens
    # the visible amounts the pages may show are not themselves tokens (the world is honest)
    visible = {SALES, BANK_IN, UNCLASSIFIED, POWER, OPEN_DUE, SHIFT, SIDE_IN, SIDE_PAID}
    assert not tokens & (visible | {SALARY_PAID})
    shown: set[int] = set(moves.typed)  # what the person typed counts as shown to them
    read = read_everything(client, funded) | read_history(client, moves)
    for where, values in read.items():
        assert not values & tokens, (persona, where, sorted(values & tokens))
        shown |= values
    secret = secrets(funded, moves)
    differences = {abs(a - b) for a, b in itertools.combinations(sorted(shown), 2)}
    assert not differences & secret, (persona, sorted(differences & secret))
    # the salary account's own close answers like a close that does not exist
    refused = client.get("/money/cash-close/", {"close": str(funded.closes["salary"].pk)})
    assert refused.status_code == 403
    assert funded.salary.account.name not in client.get("/money/").content.decode()


def test_a_correction_of_a_withheld_close_is_a_hidden_document(
    funded: Funded, client_for: Callable[..., Client], frozen_clock: Clock
) -> None:
    """Gate W1: the correction (and its document) of a close whose amounts are withheld answers
    like a missing document in History for both bundles, and is not in History's list; a
    ``cash.full`` holder opens it."""
    attack(client_for(*PERSONAS["finance_operator"]), funded, frozen_clock)
    corrections = list(CashCorrection.objects.filter(cash_account=funded.till))
    assert len(corrections) == 2  # the 40 of 5 November and the full one of 8 November
    for persona in sorted(PERSONAS):
        client = client_for(*PERSONAS[persona], "audit.read")
        listed = client.get("/history/", {"start": "2026-11-01", "end": "2026-11-10"})
        for correction in corrections:
            answer = client.get(f"/history/{correction.document_id}/")
            assert answer.status_code == 403, (persona, correction.amount_minor)
            assert correction.document.number not in listed.content.decode()
    full = client_for(*PERSONAS["finance_operator"], "audit.read", "cash.full")
    for correction in corrections:
        assert full.get(f"/history/{correction.document_id}/").status_code == 200


def test_the_scan_finds_the_funding_for_a_holder_of_cash_full(
    funded: Funded, client_for: Callable[..., Client]
) -> None:
    """Not vacuous: the same reading by the finance operator's bundle plus ``cash.full`` finds the
    funding in the one-day period, the till's balance in the reconciliation, every till close's
    expected and counted amounts and the late entry."""
    client = client_for(*PERSONAS["finance_operator"], "cash.full")
    seen = read_everything(client, funded)
    found = set().union(*seen.values())
    day4 = numbers(
        client.get("/money/", {"start": "2026-11-04", "end": "2026-11-04"}).content.decode()
    )
    assert FUNDING in day4
    assert cash.recorded_balance(funded.till) in numbers(
        client.get("/money/reconciliation/").content.decode()
    )
    for name in ("till_3", "till_5", "till_7"):
        close = funded.closes[name]
        assert {close.expected_minor, close.counted_minor} <= found, name
    assert RETURNED in found  # the late entry of the 5 November close, and the salary transfers
    assert RETURNED + 40 in found  # that close's variance
    assert cash.recorded_balance(funded.salary) in found  # the salary account's own row
    assert "withheld" not in client.get("/money/").content.decode()


def test_the_tills_figures_are_withheld_in_every_period_and_the_banks_are_complete(
    funded: Funded,
) -> None:
    viewer = context_for(_person(funded, PERSONAS["finance_operator"]), day(11, 10)).authority
    held = reports.withholding(viewer)
    assert held.mixed(funded.till) and not held.mixed(funded.bank)
    for period in _periods()[1:]:
        start, end = date.fromisoformat(period["start"]), date.fromisoformat(period["end"])
        till = reports.shown_position(held, funded.till, start, end)
        # the same cells every period, so the withholding marks no date (D09-23)
        assert [till.opening, till.cash_in, till.cash_out, till.closing] == [reports.WITHHELD] * 4
        bank = reports.shown_position(held, funded.bank, start, end)
        assert bank == reports.cash_position(funded.bank, start, end), period
        assert not bank.withheld
    # transfers between two visible accounts stay shown; the hidden ones are in nothing
    nov3 = reports.shown_position(held, funded.till, DAYS[2], DAYS[2])
    nov4 = reports.shown_position(held, funded.till, DAYS[3], DAYS[3])
    assert (nov3.transfers_out, nov4.transfers_out, nov4.transfers_in) == (SHIFT, 0, 0)
    bank = reports.shown_position(held, funded.bank, DAYS[0], DAYS[-1])
    assert (bank.opening, bank.cash_in, bank.transfers_in, bank.closing) == (
        0,
        BANK_IN,
        SHIFT,
        BANK_IN + SHIFT,
    )
    rows = {r.name: r for r in reports.control_reconciliation(viewer, DAYS[-1])}
    till_row, bank_row = rows[funded.till.account.name], rows[funded.bank.account.name]
    assert (till_row.journal, till_row.records, till_row.difference, till_row.differs) == (
        reports.WITHHELD,
        reports.WITHHELD,
        reports.WITHHELD,
        False,
    )
    assert (bank_row.journal, bank_row.records, bank_row.differs) == (
        BANK_IN + SHIFT,
        BANK_IN + SHIFT,
        False,
    )
    for name in ("till_3", "till_5", "till_7"):
        figures = reports.close_figures(held, funded.closes[name])
        assert (
            figures.expected,
            figures.counted,
            figures.variance,
            figures.uncorrected,
            figures.late,
        ) == (reports.WITHHELD,) * 5
    bank_close = reports.close_figures(held, funded.closes["bank_7"])
    assert (bank_close.expected, bank_close.counted, bank_close.variance, bank_close.late) == (
        BANK_IN + SHIFT,
        BANK_IN + SHIFT,
        0,
        0,
    )
    # an account touched by a hidden debit only (review finding 5): cash in is withheld, its own
    # visible cash out stays shown, opening and closing are withheld, in every period
    assert held.sides(funded.side) == (True, False)
    for period in _periods()[1:]:
        start, end = date.fromisoformat(period["start"]), date.fromisoformat(period["end"])
        side = reports.shown_position(held, funded.side, start, end)
        paid = SIDE_PAID if start <= DAYS[2] <= end else 0
        assert (side.opening, side.cash_in, side.cash_out, side.closing) == (
            reports.WITHHELD,
            reports.WITHHELD,
            paid,
            reports.WITHHELD,
        ), period


def test_the_pages_say_withheld_and_keep_the_untouched_accounts_figures(
    funded: Funded, client_for: Callable[..., Client]
) -> None:
    client = client_for(*PERSONAS["doctor_reviewer"])
    money = client.get("/money/", {"start": "2026-11-04", "end": "2026-11-04"}).content.decode()
    assert "withheld" in money and reports.WITHHELD_NOTE in money and "Coverage incomplete" in money
    month = numbers(client.get("/money/").content.decode())
    assert {BANK_IN, SHIFT, BANK_IN + SHIFT} <= month  # the bank's cash in, transfer in, closing
    bank_closes = client.get("/money/cash-close/", {"account": str(funded.bank.pk)})
    assert BANK_IN + SHIFT in numbers(bank_closes.content.decode())
    assert reports.WITHHELD_NOTE not in bank_closes.content.decode()
    till_closes = client.get("/money/cash-close/", {"account": str(funded.till.pk)})
    assert reports.WITHHELD_NOTE in till_closes.content.decode()
    review = client.get("/money/cash-close/", {"close": str(funded.closes["till_7"].pk)})
    page = review.content.decode()
    # the latest close is still reviewed by a second person; its variance stays shown
    assert (
        "Record review" in page
        and "The counted, expected and variance amounts are withheld" in page
    )
    assert "The counted, expected and variance amounts are withheld" in page
    assert "LCU 0.09" not in page and "counted less than expected" not in page
    reconciliation = client.get("/money/reconciliation/").content.decode()
    assert "balances withheld" in reconciliation and BANK_IN + SHIFT in numbers(reconciliation)


def test_one_rule_serves_s07_and_s09() -> None:
    from clinic.reporting.metrics import money

    used = vars(money)  # names S09's metrics import, not names they export
    assert used["hidden_line_filter"] is reports.hidden_line_filter
    assert used["touched"] is reports.touched
    assert used["WITHHELD_NOTE"] is reports.WITHHELD_NOTE


def _person(funded: Funded, capabilities: list[str]) -> Any:
    from clinic.finance.testing import make_person

    return make_person(f"syn-g21-{random_tag(6)}", capabilities, funded.pay.at)


def test_the_withheld_pages_keep_their_regions_and_fit_phone_and_laptop_width(
    funded: Funded, client_for: Callable[..., Client]
) -> None:
    """The structural audit (T23) of each S07 screen in its withheld state, as the doctor
    reviewer sees it: the till's figures say "withheld" and the page keeps its regions."""
    from clinic.ui.screens import BY_KEY
    from clinic.ui.tests.test_screens import check_page

    client = client_for(*PERSONAS["doctor_reviewer"])
    till = str(funded.till.pk)
    screens = {
        "money": ("/money/", {}),
        "expense": ("/money/expense/", {"account": till}),
        "cash_receipt": ("/money/receipt/", {"account": till}),
        "internal_transfer": ("/money/transfer/", {}),
        "cash_close": ("/money/cash-close/", {"account": till}),
        "cash_close_detail": ("/money/cash-close/", {"close": str(funded.closes["till_7"].pk)}),
        "control_reconciliation": ("/money/reconciliation/", {}),
    }
    rendered: dict[str, tuple[str, tuple[str, ...]]] = {}
    for key, (address, query) in screens.items():
        response = client.get(address, query)
        page = response.content.decode()
        check_page(page, BY_KEY[key].regions)
        if key in {"money", "cash_close", "cash_close_detail", "control_reconciliation"}:
            assert "withheld" in page, key
        rendered[address + ("?" + urlencode(query) if query else "")] = (
            page,
            BY_KEY[key].regions,
        )
    # the same pages at phone and laptop width in Chromium (the S07 browser test's checks)
    from playwright.sync_api import sync_playwright

    from clinic.ui.tests.test_browser_layout import CSS, HOST, WIDTHS, _launch, browser_problems

    stylesheet = CSS.read_bytes()
    problems: list[str] = []

    def serve(route: Any) -> None:
        path = route.request.url.removeprefix(HOST)
        if path.startswith("/static/clinic/app.css"):
            route.fulfill(status=200, content_type="text/css", body=stylesheet)
        elif path in rendered:
            route.fulfill(
                status=200, content_type="text/html; charset=utf-8", body=rendered[path][0]
            )
        else:
            route.fulfill(status=404, content_type="text/plain", body="")

    with sync_playwright() as playwright:
        browser = _launch(playwright)
        try:
            for width in WIDTHS:
                context = browser.new_context(viewport={"width": width, "height": 900})
                tab = context.new_page()
                tab.route("**/*", serve)
                for path, (_html, regions) in rendered.items():
                    tab.goto(HOST + path)
                    problems += browser_problems(tab, f"{width}px {path}", width, regions)
                context.close()
        finally:
            browser.close()
    assert not problems, "\n".join(problems[:25])


def test_a_reviewed_close_whose_amounts_are_withheld_offers_no_correction(
    funded: Funded, client_for: Callable[..., Client]
) -> None:
    """The correction form carries the amount left to correct and names its direction, so a
    person from whom the close's amounts are withheld is not offered it, and a correction posted
    anyway is refused before the service is asked (D07-26). A holder of ``cash.full`` corrects."""
    from clinic.finance.models import CashCorrection

    latest = funded.closes["till_7"]
    cash.review_cash_close(
        _reviewer(funded.pay, day(11, 10, 10)), key=uuid.uuid4(), close_id=latest.pk, note="SYN"
    )
    address = f"/money/cash-close/?close={latest.pk}"
    doctor = client_for(*PERSONAS["doctor_reviewer"])
    page = doctor.get(address).content.decode()
    assert "Post correction" not in page and 'name="remaining_minor"' not in page
    assert "any correction is posted by someone who may see them" in page
    assert "LCU 0.09" not in page and "raising" not in page and "lowering" not in page
    before = CashCorrection.objects.count()
    refused = doctor.post(
        address,
        {
            "amount": "0.09",
            "reason": "SYN",
            "source": "SYN",
            "remaining_minor": "-9",
            "key": str(uuid.uuid4()),
        },
    )
    assert refused.status_code != 302 and CashCorrection.objects.count() == before
    full = client_for(*PERSONAS["doctor_reviewer"], "cash.full")
    offered = full.get(address).content.decode()
    assert "Post correction lowering recorded cash" in offered and 'value="-9"' in offered
