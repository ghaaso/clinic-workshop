"""S07 internal transfers: one balanced document between two cash accounts (T10, T18)."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import timedelta

import pytest

from clinic.finance import cash
from clinic.finance.models import CashTransfer, JournalLine
from clinic.finance.testing import CashWorld, make_person
from clinic.finance.tests.test_expenses import net
from clinic.operations import periods
from clinic.operations.kernel import Outcome
from clinic.operations.models import PostedDocument
from clinic.operations.reversal import reverse_document
from clinic.operations.testing import context_for, lcu, random_tag
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db


def consolidated(world: CashWorld) -> int:
    return net(world.till.account) + net(world.bank.account)


def fund(world: CashWorld, minor: int) -> None:
    cash.receive_cash(
        world.ctx(),
        key=uuid.uuid4(),
        cash_account_id=world.till.pk,
        amount=lcu(minor),
        reference_source="bill_book",
        reference=f"SYN-BB-{random_tag(8)}",
    )


def move(world: CashWorld, minor: int, **kwargs: object) -> Outcome:
    return cash.transfer_cash(
        world.ctx(),
        key=uuid.uuid4(),
        source_id=kwargs.pop("source", world.till.pk),  # type: ignore[arg-type]
        target_id=kwargs.pop("target", world.bank.pk),  # type: ignore[arg-type]
        amount=lcu(minor),
        **kwargs,  # type: ignore[arg-type]
    )


def test_a_transfer_leaves_consolidated_cash_unchanged(cash_world: CashWorld) -> None:
    fund(cash_world, 5_000)
    before = consolidated(cash_world)
    outcome = move(cash_world, 3_000)
    assert consolidated(cash_world) == before == 5_000
    assert net(cash_world.till.account) == 2_000
    assert net(cash_world.bank.account) == 3_000
    assert outcome.document_number.startswith("TRF-")
    # Not income and not expense: only the two cash accounts move.
    lines = JournalLine.objects.filter(journal__document_id=outcome.document_id)
    assert {line.account_id for line in lines} == {
        cash_world.till.account_id,
        cash_world.bank.account_id,
    }
    assert sum(line.debit_minor - line.credit_minor for line in lines) == 0
    row = CashTransfer.objects.get(document_id=outcome.document_id)
    assert (row.source_id, row.target_id, row.amount_minor) == (
        cash_world.till.pk,
        cash_world.bank.pk,
        3_000,
    )


def test_a_transfer_beyond_the_source_balance_is_refused(cash_world: CashWorld) -> None:
    fund(cash_world, 100)
    with pytest.raises(ClinicError) as refused:
        move(cash_world, 101)
    assert refused.value.code is ErrorCode.INVALID_VALUE
    assert not CashTransfer.objects.exists()
    assert net(cash_world.till.account) == 100


def test_a_transfer_needs_two_accounts(cash_world: CashWorld) -> None:
    fund(cash_world, 100)
    with pytest.raises(ClinicError) as refused:
        move(cash_world, 10, target=cash_world.till.pk)
    assert refused.value.code is ErrorCode.INVALID_VALUE


def test_a_transfer_needs_both_money_capabilities(cash_world: CashWorld) -> None:
    fund(cash_world, 100)
    for held in (["money.pay"], ["money.receive"]):
        person = make_person(f"syn-{held[0].replace('.', '-')}", held, cash_world.at)
        with pytest.raises(ClinicError) as refused:
            cash.transfer_cash(
                context_for(person, cash_world.at),
                key=uuid.uuid4(),
                source_id=cash_world.till.pk,
                target_id=cash_world.bank.pk,
                amount=lcu(10),
            )
        assert refused.value.code is ErrorCode.FORBIDDEN


def test_reversing_a_transfer_restores_both_accounts(cash_world: CashWorld) -> None:
    fund(cash_world, 1_000)
    outcome = move(cash_world, 600)
    reverse_document(
        cash_world.ctx(), key=uuid.uuid4(), document_id=outcome.document_id, reason="SYN wrong"
    )
    assert (net(cash_world.till.account), net(cash_world.bank.account)) == (1_000, 0)
    # Reversing needs cash.close, not only the money capabilities (D07-10).
    operator = make_person("syn-operator", ["money.pay", "money.receive", "audit.read",
                                            "report.finance"], cash_world.at)  # fmt: skip
    second = move(cash_world, 100)
    with pytest.raises(ClinicError) as refused:
        reverse_document(
            context_for(operator, cash_world.at),
            key=uuid.uuid4(),
            document_id=second.document_id,
            reason="SYN",
        )
    assert refused.value.code is ErrorCode.FORBIDDEN


def test_a_transfer_in_a_closed_period_is_refused(cash_world: CashWorld) -> None:
    fund(cash_world, 1_000)
    yesterday = cash_world.at.date() - timedelta(days=1)
    periods.close_period(cash_world.ctx().authority, through=yesterday, reason="SYN day end")
    with pytest.raises(ClinicError) as closed:
        move(cash_world, 100, posting_date=yesterday)
    assert closed.value.code is ErrorCode.PERIOD_CLOSED
    late = move(cash_world, 100, transfer_date=yesterday)
    assert PostedDocument.objects.get(pk=late.document_id).posting_date == cash_world.at.date()


def test_moving_money_into_or_out_of_a_salary_paying_account_needs_cash_full(
    cash_world: CashWorld,
) -> None:
    payroll = cash.open_cash_account(
        cash_world.ctx().authority,
        code="SYN-PAYROLL",
        name="SYN Payroll Account",
        kind="bank",
        pays_salaries=True,
    )
    fund(cash_world, 1_000)
    held = ["money.pay", "money.receive", "audit.read", "report.finance"]
    operator = context_for(make_person("syn-operator", held, cash_world.at), cash_world.at)
    attempts: tuple[Callable[[], Outcome], ...] = (
        lambda: cash.transfer_cash(operator, key=uuid.uuid4(), source_id=cash_world.till.pk,
                                   target_id=payroll.pk, amount=lcu(100)),
        lambda: cash.receive_cash(operator, key=uuid.uuid4(), cash_account_id=payroll.pk,
                                  amount=lcu(100)),
    )  # fmt: skip
    for attempt in attempts:
        with pytest.raises(ClinicError) as refused:
            attempt()
        assert refused.value.code is ErrorCode.FORBIDDEN
    moved = move(cash_world, 100, target=payroll.pk)  # the poster holds cash.full
    assert net(payroll.account) == 100
    # The transfer is a restricted document (G07-03), seen only with payroll.read; reversing it
    # needs cash.full too, checked before any balance is read (review F1).
    document = PostedDocument.objects.get(pk=moved.document_id)
    assert (document.doc_type, document.classification) == (
        "finance.cash_transfer.salary",
        "restricted",
    )
    assert payroll.account.restricted
    for held in (["cash.close", "audit.read"], ["cash.close", "audit.read", "payroll.read"]):
        person = make_person(f"syn-closer-{len(held)}", held, cash_world.at)
        with pytest.raises(ClinicError) as reversal:
            reverse_document(context_for(person, cash_world.at), key=uuid.uuid4(),
                             document_id=moved.document_id, reason="SYN")  # fmt: skip
        assert reversal.value.code is ErrorCode.FORBIDDEN
    assert net(payroll.account) == 100
    full = make_person("syn-full", ["cash.close", "cash.full", "audit.read", "payroll.read"],
                       cash_world.at)  # fmt: skip
    reverse_document(context_for(full, cash_world.at), key=uuid.uuid4(),
                     document_id=moved.document_id, reason="SYN")  # fmt: skip
    assert net(payroll.account) == 0
