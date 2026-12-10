"""The console money setup of a fresh installation (D07-33): ``manage.py money_setup``.

On a migrated database with no account, the command, run as a person with the capabilities,
leaves a state in which every money flow posts through the existing test helpers (which reuse
an existing control account instead of creating one, so the proof is that they created none).
It is idempotent, it acts only with the named person's own capabilities, and a salary-paying
cash account is neither created nor shown for a person without ``cash.full``.

Everything here is synthetic (``syn-*`` people, ``SYN`` codes and names, LCU/2).
"""

from __future__ import annotations

import uuid
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from clinic.catalogue.models import Item
from clinic.finance import cash
from clinic.finance.models import (
    Account,
    CashAccount,
    ExpenseCategory,
    JournalLine,
    SupplierOpening,
)
from clinic.finance.supplier_testing import build_supplier_world
from clinic.finance.testing import build_cash_world, make_person
from clinic.finance.tests.test_supplier_credits import opening, post_opening
from clinic.finance.tests.test_supplier_invoices import draft, post_first
from clinic.identity.models import User
from clinic.identity.testing import Clock, enrol
from clinic.imports.testing import build_import_world, cash_row
from clinic.operations.models import AuditEvent
from clinic.operations.testing import lcu, random_tag
from clinic.people.models import PayAccrual
from clinic.people.testing import accrue, build_pay_world

pytestmark = pytest.mark.django_db
REASON = "SYN fresh installation set-up"


def _person(capabilities: list[str], frozen_clock: Clock, *, enrolled: bool = True) -> User:
    user = make_person(f"syn-setup-{random_tag()}", capabilities, frozen_clock.now())
    if enrolled:
        enrol(user, frozen_clock.now())
    # As after the person's first sign-in on the web (bootstrap sets a password change).
    User.objects.filter(pk=user.pk).update(must_change_password=False)
    user.refresh_from_db()
    return user


def _run(*args: str) -> str:
    out = StringIO()
    call_command("money_setup", *args, stdout=out)
    return out.getvalue()


def _state() -> tuple[int, int, int, int]:
    return (
        Account.objects.count(),
        CashAccount.objects.count(),
        ExpenseCategory.objects.count(),
        AuditEvent.objects.count(),
    )


def _configured(admin: User) -> None:
    _run("standard", "--as", admin.username, "--reason", REASON)
    _run(
        "cash-account", "--code", "SYN-TILL-1", "--name", "SYN Front till", "--kind", "till",
        "--as", admin.username, "--reason", REASON,
    )  # fmt: skip
    _run(
        "expense-category", "--code", "SYN-UTIL", "--name", "SYN Utilities",
        "--as", admin.username, "--reason", REASON,
    )  # fmt: skip


def test_on_an_empty_database_every_money_flow_posts_after_the_setup(
    frozen_clock: Clock, paracetamol: Item
) -> None:
    assert not Account.objects.exists()
    admin = _person(["clinic.configure", "cash.full", "payroll.read"], frozen_clock)
    _configured(admin)
    setup_accounts = set(
        Account.objects.exclude(category__in=["cash", "operating_expense"]).values_list(
            "pk", flat=True
        )
    )
    assert len(setup_accounts) == 11  # 8 ordinary controls, 3 restricted
    till = CashAccount.objects.get(account__code="SYN-TILL-1")
    utilities = ExpenseCategory.objects.get(code="SYN-UTIL")
    world = build_cash_world(frozen_clock.now())
    # A cash receipt and an expense into the command's till and category.
    cash.receive_cash(
        world.ctx(), key=uuid.uuid4(), cash_account_id=till.pk, amount=lcu(50_000),
        reference_source="bill_book", reference="SYN-BB-1",
    )  # fmt: skip
    cash.post_expense(
        world.ctx(), key=uuid.uuid4(),
        expense=cash.ExpenseInput(utilities.pk, "SYN Power Company", lcu(3_000)), pay_from=till.pk,
    )  # fmt: skip
    assert JournalLine.objects.filter(account=till.account).count() == 2
    # A supplier invoice and a supplier opening.
    suppliers = build_supplier_world(frozen_clock.now(), paracetamol)
    line = suppliers.receive("10")
    post_first(suppliers, draft(suppliers, 50_000, [(line, "5", 50_000, "")]))
    post_opening(suppliers, opening(suppliers, "payable", 12_000))
    assert SupplierOpening.objects.filter(status="posted").count() == 1
    # A cash opening (S10) and a pay accrual (S08).
    imports = build_import_world(frozen_clock.now())
    batch = imports.run(
        "cash", [cash_row("SYN-C1", imports.till.account.code, "300.00")],
        {"rows": 1, "amount_minor": 30_000},
    )  # fmt: skip
    assert batch.status == "posted"
    pay = build_pay_world(frozen_clock.now())
    assert accrue(pay, 100_000).status == "posted"
    assert PayAccrual.objects.filter(status="posted").count() == 1
    # Every flow used the command's control and payroll accounts: none was added.
    assert (
        set(
            Account.objects.exclude(category__in=["cash", "operating_expense"]).values_list(
                "pk", flat=True
            )
        )
        == setup_accounts
    )


def test_running_it_twice_changes_nothing(frozen_clock: Clock) -> None:
    admin = _person(["clinic.configure", "cash.full"], frozen_clock)
    _configured(admin)
    before = _state()
    printed = _run("standard", "--as", admin.username, "--reason", REASON)
    assert "created:" not in printed and "Nothing was created." in printed
    assert printed.count("exists:") == 12
    _configured(admin)
    assert _state() == before


def test_every_creation_writes_the_services_events_and_one_console_event(
    frozen_clock: Clock,
) -> None:
    admin = _person(["clinic.configure", "cash.full"], frozen_clock)
    _configured(admin)
    created = AuditEvent.objects.filter(action="finance.account.create")
    assert created.count() == 13  # 9 ordinary, 3 restricted, 1 cash ledger account
    assert created.filter(classification="restricted").count() == 3
    assert AuditEvent.objects.filter(action="finance.cash_account.open").count() == 1
    assert AuditEvent.objects.filter(action="finance.expense_category.add").count() == 1
    console = AuditEvent.objects.filter(action="finance.setup.console")
    assert console.count() == 3
    assert set(console.values_list("reason", flat=True)) == {REASON}
    assert set(console.values_list("actor", flat=True)) == {admin.pk}
    assert console.get(change__step="standard").classification == "restricted"


@pytest.mark.parametrize("args", [["list"], ["standard", "--reason", REASON]])
def test_a_person_without_clinic_configure_is_refused(frozen_clock: Clock, args: list[str]) -> None:
    clerk = _person(["cash.full", "payroll.read", "money.receive"], frozen_clock)
    before = _state()
    with pytest.raises(CommandError, match="cannot perform"):
        _run(*args, "--as", clerk.username)
    assert _state() == before


def test_a_privileged_capability_needs_an_enrolled_second_step(frozen_clock: Clock) -> None:
    unenrolled = _person(["clinic.configure"], frozen_clock, enrolled=False)
    with pytest.raises(CommandError, match="cannot perform"):
        _run("standard", "--as", unenrolled.username, "--reason", REASON)
    assert not Account.objects.exists()


def test_an_unknown_person_and_a_blank_reason_are_refused(frozen_clock: Clock) -> None:
    admin = _person(["clinic.configure"], frozen_clock)
    with pytest.raises(CommandError, match="No active account"):
        _run("standard", "--as", "syn-nobody", "--reason", REASON)
    with pytest.raises(CommandError, match="reason is required"):
        _run("standard", "--as", admin.username, "--reason", "  ")
    assert not Account.objects.exists()


def test_a_salary_paying_account_needs_cash_full_and_is_not_revealed_without_it(
    frozen_clock: Clock,
) -> None:
    configurer = _person(["clinic.configure"], frozen_clock)
    full = _person(["clinic.configure", "cash.full"], frozen_clock)
    salary = ["cash-account", "--code", "SYN-SAL-1", "--name", "SYN Salary bank", "--kind", "bank",
              "--pays-salaries", "--reason", REASON]  # fmt: skip
    with pytest.raises(CommandError, match="cannot perform"):
        _run(*salary, "--as", configurer.username)
    assert not CashAccount.objects.exists()
    assert "created: SYN-SAL-1 SYN Salary bank (bank, pays salaries)" in _run(
        *salary, "--as", full.username
    )
    assert "SYN-SAL-1" in _run("list", "--as", full.username)
    hidden = _run("list", "--as", configurer.username)
    assert "SYN-SAL-1" not in hidden and "Salary" not in hidden and "salar" not in hidden
    assert "cash accounts: none" in hidden
    # Asking for its code as an ordinary account gets the refusal any used code gets.
    standard = _run("standard", "--as", configurer.username, "--reason", REASON)
    assert "PAYROLL" not in standard and "OPENING_CONTROL_R" not in standard
    assert standard.count("a restricted account (shown to holders") == 3
    for code in ("SYN-SAL-1", "SALES_RECEIPT_CONTROL"):
        with pytest.raises(CommandError) as refused:
            _run(
                "cash-account", "--code", code, "--name", "SYN Till", "--kind", "bank",
                "--as", configurer.username, "--reason", REASON,
            )  # fmt: skip
        assert refused.value.args[0] == "That account code is already used."


def test_two_active_accounts_of_a_control_category_are_reported_not_changed(
    frozen_clock: Clock,
) -> None:
    from clinic.finance import ledger
    from clinic.identity.permissions import Authority

    admin = _person(["clinic.configure"], frozen_clock)
    authority = Authority(admin, mfa_verified=True, at=frozen_clock.now())
    for code in ("SYN-EP-1", "SYN-EP-2"):
        ledger.create_account(authority, code=code, name="SYN payable", category="expense_payable")
    with pytest.raises(CommandError, match="2 active expense payable accounts"):
        _run("standard", "--as", admin.username, "--reason", REASON)
    assert Account.objects.filter(category="expense_payable").count() == 2
    # The rest was still set up, and the listing names both.
    assert (
        Account.objects.filter(code__in=["SALES_RECEIPT_CONTROL", "PAYROLL_PAYABLE"]).count() == 2
    )
    assert "expense payable: SYN-EP-1, SYN-EP-2" in _run("list", "--as", admin.username)


def test_more_operating_expense_accounts_keep_the_standard_step_green(
    frozen_clock: Clock,
) -> None:
    """Second review P2: an expense category names its own account, so a second operating
    expense account (the documented ``expense-account`` step) is not a problem; a category
    already set up is reported before its account is looked up again."""
    admin = _person(["clinic.configure"], frozen_clock)
    _configured(admin)
    _run(
        "expense-account", "--code", "SYN-EXP-2", "--name", "SYN Repairs",
        "--as", admin.username, "--reason", REASON,
    )  # fmt: skip
    before = _state()
    assert "OPERATING_EXPENSE, SYN-EXP-2" in _run(
        "standard", "--as", admin.username, "--reason", REASON
    )
    again = _run(
        "expense-category", "--code", "SYN-UTIL", "--name", "SYN Utilities",
        "--as", admin.username, "--reason", REASON,
    )  # fmt: skip
    assert "exists: SYN-UTIL SYN Utilities (into OPERATING_EXPENSE)" in again
    assert _state() == before


def test_the_console_records_its_label_and_user_and_refuses_what_the_web_would_stop(
    frozen_clock: Clock,
) -> None:
    from datetime import timedelta

    admin = _person(["clinic.configure"], frozen_clock)
    _run("standard", "--as", admin.username, "--reason", REASON)
    event = AuditEvent.objects.get(action="finance.setup.console")
    assert event.actor_label == "console:money-setup"
    assert "console_user" in event.change
    before = _state()
    admin.must_change_password = True
    admin.save(update_fields=["must_change_password"])
    with pytest.raises(CommandError, match="must change their password"):
        _run("list", "--as", admin.username)
    admin.must_change_password = False
    admin.locked_until = frozen_clock.now() + timedelta(minutes=5)
    admin.save(update_fields=["must_change_password", "locked_until"])
    with pytest.raises(CommandError, match="locked"):
        _run("standard", "--as", admin.username, "--reason", REASON)
    assert _state() == before


def test_a_code_longer_than_an_account_code_is_refused(frozen_clock: Clock) -> None:
    admin = _person(["clinic.configure"], frozen_clock)
    with pytest.raises(CommandError, match="at most 32"):
        _run(
            "cash-account", "--code", "SYN-" + "T" * 29, "--name", "SYN Till", "--kind", "till",
            "--as", admin.username, "--reason", REASON,
        )  # fmt: skip
    assert not CashAccount.objects.exists()


def test_payroll_read_sees_the_restricted_accounts_but_not_a_salary_till(
    frozen_clock: Clock,
) -> None:
    full = _person(["clinic.configure", "cash.full"], frozen_clock)
    reader = _person(["clinic.configure", "payroll.read"], frozen_clock)
    _run("standard", "--as", full.username, "--reason", REASON)
    _run(
        "cash-account", "--code", "SYN-SAL-1", "--name", "SYN Salary bank", "--kind", "bank",
        "--pays-salaries", "--as", full.username, "--reason", REASON,
    )  # fmt: skip
    listed = _run("list", "--as", reader.username)
    assert "PAYROLL_PAYABLE" in listed and "OPENING_CONTROL_R" in listed
    assert "SYN-SAL-1" not in listed and "cash accounts: none" in listed
    salary_event = AuditEvent.objects.get(
        action="finance.setup.console", change__step="cash-account"
    )
    assert salary_event.classification == "restricted"
