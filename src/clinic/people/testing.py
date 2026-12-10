"""Synthetic S08 test world: pay people, staff records, periods, payroll accounts and a
salary-paying cash account, built on S07's ``build_cash_world``.

Everything is invented: ``syn-*`` usernames, ``SYN-EMP-*`` staff codes, ``SYN Staff *`` labels,
the synthetic LCU/2 currency and amounts. None of it describes the clinic's staff or pay (Q-09).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

import pytest
from django.db.models import Sum

from clinic.finance import cash, ledger
from clinic.finance.models import Account, CashAccount, JournalLine
from clinic.finance.testing import CashWorld, build_cash_world, make_person
from clinic.identity.models import User
from clinic.identity.permissions import Authority
from clinic.operations.kernel import CommandContext, Outcome
from clinic.operations.testing import context_for, lcu, random_tag
from clinic.people import accruals, payments, staff
from clinic.people.models import Employee, PayAccrual, PayPeriod

# Proposed holders for the tests only (Q-03 assigns real people): the maker prepares drafts,
# the approver approves them, the payer records payments from the salary-paying account.
MAKER_CAPABILITIES = ["payroll.read", "payroll.write"]
APPROVER_CAPABILITIES = ["payroll.read", "payroll.approve"]
PAYER_CAPABILITIES = ["payroll.read", "payroll.pay", "cash.full"]


@dataclass(slots=True)
class PayWorld:
    cash: CashWorld
    maker: User
    approver: User
    payer: User
    salary: CashAccount
    employee: Employee
    other: Employee
    october: PayPeriod
    november: PayPeriod
    at: datetime

    def authority(self, user: User | None = None) -> Authority:
        return Authority(user or self.maker, mfa_verified=True, at=self.at)

    def ctx(self, user: User | None = None, at: datetime | None = None) -> CommandContext:
        return context_for(user or self.maker, at or self.at)

    def fund(self, minor: int) -> None:
        """Put synthetic cash into the salary-paying account (an S07 receipt, needs cash.full)."""
        cash.receive_cash(
            self.cash.ctx(),
            key=uuid.uuid4(),
            cash_account_id=self.salary.pk,
            amount=lcu(minor),
            reference_source="slip",
            reference=f"SYN-SLIP-{random_tag(8)}",
        )


def payroll_accounts(authority: Authority) -> dict[str, Account]:
    """The restricted payroll expense and payable accounts (one each), created on first use."""
    found = {}
    for category in ("payroll_expense", "payroll_payable"):
        existing = Account.objects.filter(category=category, restricted=True).first()
        found[category] = existing or ledger.create_account(
            authority,
            code=f"SYN-{category}"[:32],
            name=f"SYN {category.replace('_', ' ')}",
            category=category,
            restricted=True,
        )
    return found


def build_pay_world(at: datetime, suffix: str = "") -> PayWorld:
    tag = suffix or random_tag(6)
    world = build_cash_world(at, tag)
    maker = make_person(f"syn-pay-maker-{tag}", MAKER_CAPABILITIES, at)
    approver = make_person(f"syn-pay-approver-{tag}", APPROVER_CAPABILITIES, at)
    payer = make_person(f"syn-pay-payer-{tag}", PAYER_CAPABILITIES, at)
    configure = Authority(world.poster, mfa_verified=True, at=at)
    payroll_accounts(configure)
    salary = cash.open_cash_account(
        configure,
        code=f"SYN-SAL-{tag}",
        name=f"SYN Salary account {tag}",
        kind="bank",
        pays_salaries=True,
    )
    authority = Authority(maker, mfa_verified=True, at=at)
    employee = staff.create_employee(
        authority, staff_code=f"SYN-EMP-A-{tag}", label=f"SYN Staff A {tag}"
    )
    other = staff.create_employee(
        authority, staff_code=f"SYN-EMP-B-{tag}", label=f"SYN Staff B {tag}"
    )
    october = staff.add_period(
        authority, employee_id=employee.pk, start=date(2026, 10, 1), end=date(2026, 10, 31)
    )
    november = staff.add_period(
        authority, employee_id=employee.pk, start=date(2026, 11, 1), end=date(2026, 11, 30)
    )
    return PayWorld(world, maker, approver, payer, salary, employee, other, october, november, at)


@pytest.fixture
def pay_world(frozen_clock: Any) -> PayWorld:
    return build_pay_world(frozen_clock.now())


__all__ = ["PayWorld", "build_pay_world", "lcu", "pay_world", "payroll_accounts"]


# --- helpers for the accrual tests ------------------------------------------------------------


def balance(category: str, counterparty: uuid.UUID | None = None) -> int:
    """Debits less credits on the restricted account of ``category`` (an independent oracle:
    read straight from the posted journal lines, not from the services' figures)."""
    lines = JournalLine.objects.filter(account__category=category, account__restricted=True)
    if counterparty is not None:
        lines = lines.filter(counterparty_id=counterparty)
    totals = lines.aggregate(d=Sum("debit_minor"), c=Sum("credit_minor"))
    return int(totals["d"] or 0) - int(totals["c"] or 0)


def draft_accrual(
    world: PayWorld,
    base: int,
    *,
    period: PayPeriod | None = None,
    source: str | None = None,
    components: tuple[tuple[str, int], ...] = (),
) -> PayAccrual:
    """A maker's draft with ``components`` given as (kind, minor) pairs."""
    authority = world.authority(world.maker)
    draft = accruals.start_accrual(
        authority,
        period_id=(period or world.october).pk,
        base=lcu(base),
        source_reference=source or f"SYN-PAYSHEET-{random_tag(8)}",
    )
    for number, (kind, minor) in enumerate(components, start=1):
        draft.refresh_from_db()
        accruals.add_component(
            authority,
            draft.pk,
            draft.version,
            kind=kind,
            amount=lcu(minor),
            label=f"SYN line {number}",
            reason=f"SYN agreed adjustment {number}",
        )
    draft.refresh_from_db()
    return draft


def approve(world: PayWorld, draft: PayAccrual, *, key: uuid.UUID | None = None) -> Outcome:
    draft.refresh_from_db()
    return accruals.approve(
        world.ctx(world.approver), key=key or uuid.uuid4(), accrual_id=draft.pk,
        version=draft.version,
    )  # fmt: skip


def accrue(world: PayWorld, base: int, **options: Any) -> PayAccrual:
    """A posted accrual: drafted by the maker, approved by the approver."""
    draft = draft_accrual(world, base, **options)
    approve(world, draft)
    draft.refresh_from_db()
    return draft


def pay(
    world: PayWorld, original: PayAccrual, minor: int, *, key: uuid.UUID | None = None
) -> Outcome:
    """The payer records ``minor`` paid from the salary account against ``original``."""
    return payments.record_payment(
        world.ctx(world.payer),
        key=key or uuid.uuid4(),
        employee_id=original.employee_id,
        cash_account_id=world.salary.pk,
        allocations=[(original.pk, lcu(minor))],
    )


def correct(world: PayWorld, original: PayAccrual, base: int) -> PayAccrual:
    """A posted correction of ``original`` to a new ``base`` (components copied)."""
    draft = accruals.start_correction(
        world.authority(world.maker),
        accrual_id=original.pk,
        base=lcu(base),
        reason="SYN agreed correction",
    )
    approve(world, draft)
    draft.refresh_from_db()
    return draft
