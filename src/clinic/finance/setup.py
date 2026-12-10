"""Money setup of a fresh installation, from the server console (D07-33).

On a freshly migrated database nothing creates the accounts the money modules resolve: the
control accounts each posting service looks up by category (``cash.control_account``,
exactly one active ordinary account per category, D07-05), the restricted opening control and
payroll accounts, the tills and bank accounts and the expense categories. Before this module
only the synthetic seeder created them. These functions are that setup for a real
installation; ``manage.py money_setup`` calls them. Each one only calls the existing
configuration service as the acting person, whose own capabilities that service checks
(``clinic.configure``; a salary-paying cash account also needs ``cash.full`` here), and each
is idempotent: what already exists is reported, never changed or duplicated.

Codes and names are free text: a real clinic's tills and accounts need no SYN token, and no
synthetic-only guard applies to them (D11-18 covers only the importer and staff records).
"""

from __future__ import annotations

import getpass
from dataclasses import dataclass, field
from typing import Final

from django.db import transaction

from clinic.finance import cash, ledger
from clinic.finance.models import ACCOUNT_CATEGORIES, Account, CashAccount, ExpenseCategory
from clinic.identity.permissions import Authority
from clinic.imports import openings
from clinic.operations.models import AuditEvent
from clinic.people import accruals
from clinic.shared.errors import ClinicError, ErrorCode

LABELS: Final = dict(ACCOUNT_CATEGORIES)
# Every ordinary account a posting service resolves by category, with what needs it (derived
# from the ``control_account(...)`` calls in finance and imports, 10 November 2026).
CONTROLS: Final[dict[str, str]] = {
    "sales_receipt_control": "cash receipts from sales (S07 receive_cash)",
    "unclassified_receipt_control": "other cash receipts (S07 receive_cash)",
    "expense_payable": "expenses (S07 post_expense)",
    "correction_control": "authorized cash corrections (S07)",
    "supplier_payable": "supplier invoices, payments, credits and openings (S06)",
    "purchases_control": "supplier invoices and credits (S06)",
    "supplier_advance": "supplier advances, credits and openings (S06)",
    "opening_control": "every opening: supplier (S06), stock, cash (S10)",
}
OPERATING_EXPENSE: Final = "operating_expense"  # what an expense category books into (S07)
# Restricted accounts created by their own services: the restricted opening control (cash
# openings of salary-paying accounts and unpaid pay, S10) and payroll expense and payable (S08).
RESTRICTED: Final[dict[str, str]] = {
    "opening_control": "openings of salary-paying cash and of unpaid pay (S10)",
    "payroll_expense": "pay accruals (S08)",
    "payroll_payable": "pay accruals, payments and pay openings (S08, S10)",
}
CODE_LIMIT: Final = 32


def _invalid(message: str) -> ClinicError:
    return ClinicError(ErrorCode.INVALID_VALUE, message)


@dataclass(slots=True)
class Report:
    """What one setup step found, created, and could not settle."""

    existing: list[str] = field(default_factory=list)
    created: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    restricted_created: bool = False
    ids: list[str] = field(default_factory=list)

    def made(self, text: str, pk: object, *, restricted: bool = False) -> None:
        self.created.append(text)
        self.ids.append(str(pk))
        self.restricted_created = self.restricted_created or restricted


def _record(authority: Authority, step: str, report: Report, reason: str) -> None:
    """The console's own event with the mandatory reason, beside the services' events."""
    if not report.created:
        return
    try:
        console_user = getpass.getuser()
    except (KeyError, OSError):  # no user name in the environment
        console_user = ""
    AuditEvent.objects.create(
        at=authority.at,
        action="finance.setup.console",
        outcome="ok",
        classification="restricted" if report.restricted_created else "finance",
        actor=authority.user,
        actor_label="console:money-setup",
        reason=reason[:300],
        change={"step": step, "created": report.ids, "console_user": console_user[:64]},
    )


def _clean_code(code: str) -> str:
    cleaned = " ".join(code.split())
    if not cleaned:
        raise _invalid("Enter the code.")
    if len(cleaned) > CODE_LIMIT:
        raise _invalid(f"A code has at most {CODE_LIMIT} characters.")
    return cleaned


def _require_reason(reason: str) -> str:
    cleaned = " ".join(reason.split())
    if not cleaned:
        raise _invalid("A reason is required (--reason).")
    return cleaned


def standard(authority: Authority, *, reason: str) -> Report:
    """Exactly one active ordinary account per control category, one ordinary operating
    expense account, the restricted opening control and the payroll accounts."""
    why = _require_reason(reason)
    authority.require("clinic.configure")
    report = Report()
    with transaction.atomic():
        for category, need in {**CONTROLS, OPERATING_EXPENSE: "expense categories (S07)"}.items():
            found = list(
                Account.objects.filter(category=category, is_active=True, restricted=False)
            )
            if len(found) == 1 or (found and category == OPERATING_EXPENSE):
                # A control is resolved by category, so exactly one; expense categories name
                # their own operating-expense account, so any number of those is fine.
                codes = ", ".join(sorted(a.code for a in found))
                report.existing.append(f"{codes} ({LABELS[category]}; {need})")
            elif found:
                report.problems.append(
                    f"{len(found)} active {LABELS[category]} accounts; posting needs exactly "
                    f"one ({need}). Nothing was changed."
                )
            else:
                made = ledger.create_account(
                    authority,
                    code=category.upper(),
                    name=LABELS[category].capitalize(),
                    category=category,
                )
                report.made(f"{made.code} ({LABELS[category]}; {need})", made.pk)
        restricted_before = set(
            Account.objects.filter(restricted=True).values_list("pk", flat=True)
        )
        configured = {
            "opening_control": openings.configure_restricted_control(authority),
            **accruals.configure_payroll_accounts(authority),
        }
        # The same rule as ``listing``: the restricted accounts are named only to a person who
        # may read them; the others learn that the restricted set-up exists, as every
        # installation has it.
        sees_restricted = authority.has("cash.full") or authority.has("payroll.read")
        for category, account in configured.items():
            text = (
                f"{account.code} ({LABELS[category]}, restricted; {RESTRICTED[category]})"
                if sees_restricted
                else "a restricted account (shown to holders of payroll.read or cash.full)"
            )
            if account.pk in restricted_before:
                report.existing.append(text)
            else:
                report.made(text, account.pk, restricted=True)
        _record(authority, "standard", report, why)
    return report


def cash_account(
    authority: Authority, *, code: str, name: str, kind: str, pays_salaries: bool, reason: str
) -> Report:
    """A till or bank account. A salary-paying one needs ``cash.full`` too (its balance and
    history are payroll-sensitive); without it the person learns nothing more about such an
    account than that a code is already used."""
    why = _require_reason(reason)
    authority.require("clinic.configure")
    if pays_salaries:
        authority.require("cash.full")
    cleaned_code, cleaned_name = _clean_code(code), " ".join(name.split())
    if not cleaned_name:
        raise _invalid("Enter the code and the name.")
    report = Report()
    with transaction.atomic():
        account = Account.objects.filter(code=cleaned_code).first()
        if account is not None:
            existing = CashAccount.objects.filter(account=account).first()
            may_see = existing is not None and (
                not existing.pays_salaries or authority.has("cash.full")
            )
            if (
                may_see
                and existing is not None
                and (existing.kind, existing.pays_salaries) == (kind, pays_salaries)
                and account.is_active
            ):
                report.existing.append(_cash_text(existing))
                return report
            raise _invalid("That account code is already used.")
        made = cash.open_cash_account(
            authority, code=cleaned_code, name=cleaned_name, kind=kind, pays_salaries=pays_salaries
        )
        report.made(_cash_text(made), made.pk, restricted=pays_salaries)
        _record(authority, "cash-account", report, why)
    return report


def _cash_text(account: CashAccount) -> str:
    salary = ", pays salaries" if account.pays_salaries else ""
    return f"{account.account.code} {account.account.name} ({account.kind}{salary})"


def expense_account(authority: Authority, *, code: str, name: str, reason: str) -> Report:
    """One more ordinary operating-expense account, for expense categories to book into."""
    why = _require_reason(reason)
    authority.require("clinic.configure")
    cleaned_code = _clean_code(code)
    report = Report()
    with transaction.atomic():
        found = Account.objects.filter(code=cleaned_code).first()
        if found is not None:
            if found.category == OPERATING_EXPENSE and not found.restricted and found.is_active:
                report.existing.append(f"{found.code} {found.name} (operating expense)")
                return report
            raise _invalid("That account code is already used.")
        made = ledger.create_account(
            authority, code=cleaned_code, name=name, category=OPERATING_EXPENSE
        )
        report.made(f"{made.code} {made.name} (operating expense)", made.pk)
        _record(authority, "expense-account", report, why)
    return report


def expense_category(
    authority: Authority, *, code: str, name: str, account_code: str = "", reason: str
) -> Report:
    """A permitted expense category, booking into the named operating-expense account, or
    into the only one when there is exactly one."""
    why = _require_reason(reason)
    authority.require("clinic.configure")
    cleaned_code = _clean_code(code)
    report = Report()
    with transaction.atomic():
        found = ExpenseCategory.objects.filter(code=cleaned_code).first()
        named = " ".join(account_code.split())
        if found is not None and (not named or found.expense_account.code == named):
            report.existing.append(f"{found.code} {found.name} (into {found.expense_account.code})")
            return report
        ordinary = Account.objects.filter(
            category=OPERATING_EXPENSE, is_active=True, restricted=False
        )
        if account_code:
            target = ordinary.filter(code=named).first()
            if target is None:
                raise _invalid("No active ordinary operating-expense account has that code.")
        else:
            choices = list(ordinary[:2])
            if len(choices) != 1:
                raise _invalid(
                    "Name the operating-expense account (--account): there is "
                    f"{'none' if not choices else 'more than one'}."
                )
            target = choices[0]
        if found is not None:
            raise _invalid("That category code is already used, with another account.")
        made = cash.add_expense_category(
            authority, code=cleaned_code, name=name, expense_account=target
        )
        report.made(f"{made.code} {made.name} (into {target.code})", made.pk)
        _record(authority, "expense-category", report, why)
    return report


def listing(authority: Authority) -> list[str]:
    """What is set up and what is missing. A salary-paying cash account is shown only to a
    holder of ``cash.full``; restricted ledger accounts only to a holder of ``payroll.read``
    or ``cash.full``. Nothing says that anything was left out."""
    authority.require("clinic.configure")
    sees_salary = authority.has("cash.full")
    sees_restricted = sees_salary or authority.has("payroll.read")
    lines = []
    for category, need in {**CONTROLS, OPERATING_EXPENSE: "expense categories (S07)"}.items():
        found = Account.objects.filter(category=category, is_active=True, restricted=False)
        codes = ", ".join(a.code for a in found.order_by("code")) or "MISSING"
        lines.append(f"{LABELS[category]}: {codes} (needed by {need})")
    if sees_restricted:
        for category, need in RESTRICTED.items():
            found = Account.objects.filter(category=category, is_active=True, restricted=True)
            codes = ", ".join(a.code for a in found.order_by("code")) or "MISSING"
            lines.append(f"{LABELS[category]}, restricted: {codes} (needed by {need})")
    tills = CashAccount.objects.select_related("account").order_by("account__code")
    shown = [t for t in tills if t.account.is_active and (sees_salary or not t.pays_salaries)]
    lines.append("cash accounts: " + ("; ".join(_cash_text(t) for t in shown) or "none"))
    categories = ExpenseCategory.objects.select_related("expense_account").order_by("code")
    lines.append(
        "expense categories: "
        + ("; ".join(f"{c.code} {c.name} (into {c.expense_account.code})" for c in categories)
           or "none")
    )  # fmt: skip
    return lines
