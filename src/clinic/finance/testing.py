"""Synthetic S07 test world: people, cash accounts, control accounts and expense categories.

Everything is invented (``syn-*`` usernames, ``SYN`` names, the synthetic LCU/2 currency).
S06 and S08 can build on ``build_cash_world`` for supplier and pay payments through
``clinic.finance.cash.pay_out``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

import pytest

from clinic.finance import cash, ledger
from clinic.finance.models import Account, CashAccount, ExpenseCategory
from clinic.identity import services as identity
from clinic.identity.models import User
from clinic.identity.permissions import Authority
from clinic.operations.kernel import CommandContext
from clinic.operations.testing import context_for, lcu, random_tag

# The S07 posting, reading and closing capabilities (console grants: no second reviewer needed).
CASH_CAPABILITIES = [
    "expense.post",
    "money.pay",
    "money.receive",
    "cash.close",
    "cash.full",
    "audit.read",
    "report.finance",
    "clinic.configure",
]
CONTROL_CATEGORIES = (
    "expense_payable",
    "sales_receipt_control",
    "unclassified_receipt_control",
    "correction_control",
)


def make_person(username: str, capabilities: list[str], at: datetime) -> User:
    user, _ = identity.console_bootstrap(
        username,
        "SYN " + username.removeprefix("syn-").replace("-", " ").title(),
        capabilities,
        reason="synthetic S07 test",
        at=at,
    )
    return user


@dataclass(slots=True)
class CashWorld:
    poster: User
    reviewer: User
    till: CashAccount
    bank: CashAccount
    controls: dict[str, Account]
    utilities: ExpenseCategory
    cleaning: ExpenseCategory
    at: datetime

    def ctx(self, at: datetime | None = None, user: User | None = None) -> CommandContext:
        return context_for(user or self.poster, at or self.at)

    def reviewer_ctx(self, at: datetime | None = None) -> CommandContext:
        return context_for(self.reviewer, at or self.at)


def _control(authority: Authority, category: str) -> Account:
    existing = Account.objects.filter(category=category, is_active=True, restricted=False).first()
    return existing or ledger.create_account(
        authority, code=f"SYN-{category}"[:32], name=f"SYN {category}", category=category
    )


def build_cash_world(at: datetime, suffix: str = "") -> CashWorld:
    tag = suffix or random_tag(6)
    poster = make_person(f"syn-cashier-{tag}", CASH_CAPABILITIES, at)
    reviewer = make_person(f"syn-reviewer-{tag}", CASH_CAPABILITIES, at)
    authority = Authority(poster, mfa_verified=True, at=at)
    controls = {category: _control(authority, category) for category in CONTROL_CATEGORIES}
    till = cash.open_cash_account(
        authority, code=f"SYN-TILL-{tag}", name=f"SYN Till {tag}", kind="till"
    )
    bank = cash.open_cash_account(
        authority, code=f"SYN-BANK-{tag}", name=f"SYN Bank {tag}", kind="bank"
    )
    expense_account = ledger.create_account(
        authority,
        code=f"SYN-OPEX-{tag}",
        name=f"SYN Operating expense {tag}",
        category="operating_expense",
    )
    utilities = cash.add_expense_category(
        authority,
        code=f"SYN-UTIL-{tag}",
        name=f"SYN Utilities {tag}",
        expense_account=expense_account,
    )
    cleaning = cash.add_expense_category(
        authority,
        code=f"SYN-CLEAN-{tag}",
        name=f"SYN Cleaning {tag}",
        expense_account=expense_account,
    )
    return CashWorld(poster, reviewer, till, bank, controls, utilities, cleaning, at)


@pytest.fixture
def cash_world(frozen_clock: Any) -> CashWorld:
    return build_cash_world(frozen_clock.now())


__all__ = ["CashWorld", "build_cash_world", "cash_world", "lcu"]
