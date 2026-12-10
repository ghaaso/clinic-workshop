"""S07 fault injection: a failure at any checkpoint a command passes rolls the whole command
back, its key stays free, and the same command then posts normally (T13, as far as S07 goes).

The checkpoints each command passes are found by running it once with a recording hook inside
a transaction that is then rolled back, so the list cannot drift from the code.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest
from django.db import transaction

from clinic.finance import cash
from clinic.finance.cash import ExpenseInput
from clinic.finance.models import (
    Allocation,
    CashAccount,
    CashClose,
    CashCloseReview,
    CashCorrection,
    CashReceipt,
    CashTransfer,
    Expense,
    Journal,
    JournalLine,
    Obligation,
    Payee,
    Payment,
    ReceiptClassification,
    Settlement,
)
from clinic.finance.testing import CashWorld
from clinic.operations import faults
from clinic.operations.models import AuditEvent, DocumentCounter, OperationRecord, PostedDocument
from clinic.operations.reversal import reverse_document
from clinic.operations.testing import lcu

pytestmark = pytest.mark.django_db

COUNTED = (
    PostedDocument, Journal, JournalLine, Obligation, Settlement, Allocation, Payee, Expense,
    Payment, CashReceipt, ReceiptClassification, CashTransfer, CashClose, CashCloseReview,
    CashCorrection, OperationRecord, DocumentCounter,
)  # fmt: skip


def counts() -> dict[str, int]:
    found = {model.__name__: model.objects.count() for model in COUNTED}
    found["audit ok"] = AuditEvent.objects.filter(outcome="ok").count()
    return found


class Rollback(Exception):
    pass


def reached(command: Callable[[uuid.UUID], Any]) -> list[str]:
    names: list[str] = []
    try:
        with transaction.atomic(), faults.inject(names.append):
            command(uuid.uuid4())
            raise Rollback
    except Rollback:
        pass
    return names


def commands(world: CashWorld) -> dict[str, Callable[[uuid.UUID], Any]]:
    """Every S07 posting command, and the generic reversal through S07's ledger checks, ready
    to run once against a funded world."""
    unclassified = CashReceipt.objects.get(reference="")
    close = CashClose.objects.get(cash_account=world.till)
    pending = CashClose.objects.get(cash_account=world.bank)
    accrued = Expense.objects.get()
    petty = CashAccount.objects.exclude(pk__in=[world.till.pk, world.bank.pk]).get()
    return {
        "expense accrued": lambda key: cash.post_expense(
            world.ctx(),
            key=key,
            expense=ExpenseInput(world.utilities.pk, "SYN Accrued Payee", lcu(400)),
        ),
        "payment": lambda key: cash.pay_expense(
            world.ctx(),
            key=key,
            expense_id=accrued.pk,
            cash_account_id=world.till.pk,
            amount=lcu(100),
        ),
        "review": lambda key: cash.review_cash_close(
            world.reviewer_ctx(), key=key, close_id=pending.pk, note="SYN"
        ),
        "reversal": lambda key: reverse_document(
            world.ctx(), key=key, document_id=unclassified.document_id, reason="SYN undo"
        ),
        "expense paid now": lambda key: cash.post_expense(
            world.ctx(),
            key=key,
            expense=ExpenseInput(world.utilities.pk, "SYN New Payee", lcu(500)),
            pay_from=world.till.pk,
        ),
        "receipt": lambda key: cash.receive_cash(
            world.ctx(),
            key=key,
            cash_account_id=world.till.pk,
            amount=lcu(300),
            reference_source="bill_book",
            reference="SYN-BB-FAULT",
        ),
        "classification": lambda key: cash.classify_receipt(
            world.ctx(),
            key=key,
            receipt_id=unclassified.pk,
            reference_source="external_system",
            reference="SYN-EXT-FAULT",
            reason="SYN",
        ),
        "transfer": lambda key: cash.transfer_cash(
            world.ctx(),
            key=key,
            source_id=world.till.pk,
            target_id=world.bank.pk,
            amount=lcu(200),
        ),
        "close": lambda key: cash.record_cash_close(
            world.ctx(),
            key=key,
            cash_account_id=petty.pk,
            cutoff_date=world.at.date() - timedelta(days=1),
            counted=lcu(0),
            evidence="SYN-SHEET-FAULT",
        ),
        "correction": lambda key: cash.correct_cash(
            world.reviewer_ctx(),
            key=key,
            close_id=close.pk,
            amount=lcu(100),
            reason="SYN",
            source="SYN-SLIP",
        ),
    }


@pytest.fixture
def funded(cash_world: CashWorld) -> CashWorld:
    cash.receive_cash(
        cash_world.ctx(),
        key=uuid.uuid4(),
        cash_account_id=cash_world.till.pk,
        amount=lcu(10_000),
        reference_source="bill_book",
        reference="SYN-BB-FUND",
    )
    cash.receive_cash(
        cash_world.ctx(), key=uuid.uuid4(), cash_account_id=cash_world.till.pk, amount=lcu(50)
    )
    outcome = cash.record_cash_close(
        cash_world.ctx(),
        key=uuid.uuid4(),
        cash_account_id=cash_world.till.pk,
        cutoff_date=cash_world.at.date(),
        counted=lcu(9_800),
        evidence="SYN-SHEET-1",
    )
    cash.review_cash_close(
        cash_world.reviewer_ctx(), key=uuid.uuid4(), close_id=outcome.result["close_id"]
    )
    cash.record_cash_close(
        cash_world.ctx(),
        key=uuid.uuid4(),
        cash_account_id=cash_world.bank.pk,
        cutoff_date=cash_world.at.date(),
        counted=lcu(0),
        evidence="SYN-SHEET-2",
    )
    cash.post_expense(
        cash_world.ctx(),
        key=uuid.uuid4(),
        expense=ExpenseInput(cash_world.utilities.pk, "SYN Water Board", lcu(300)),
    )
    cash.open_cash_account(  # an account with nothing posted yet, for the close path
        cash_world.ctx().authority, code="SYN-PETTY-FAULT", name="SYN Petty", kind="till"
    )
    return cash_world


NAMES = [
    "expense accrued", "expense paid now", "payment", "receipt", "classification", "transfer",
    "close", "review", "correction", "reversal",
]  # fmt: skip
WITHOUT_JOURNAL = {
    "close": {"after_document", "after_close_lock", "before_commit"},
    "review": {"after_document", "after_audit", "before_commit"},
}


@pytest.mark.parametrize("name", NAMES)
def test_a_fault_at_any_checkpoint_rolls_the_whole_command_back(
    funded: CashWorld, name: str
) -> None:
    command = commands(funded)[name]
    points = reached(command)
    expected = WITHOUT_JOURNAL.get(
        name, {"after_document", "after_journal", "after_audit", "before_commit"}
    )
    assert expected <= set(points), points
    before = counts()
    till, bank = cash.recorded_balance(funded.till), cash.recorded_balance(funded.bank)
    key = uuid.uuid4()
    for point in dict.fromkeys(points):
        with faults.inject(faults.fail_at(point)), pytest.raises(faults.InjectedFault):
            command(key)
        assert counts() == before, (name, point)
        assert (cash.recorded_balance(funded.till), cash.recorded_balance(funded.bank)) == (
            till,
            bank,
        ), (name, point)
    outcome = command(key)  # the key was never taken: the same command now posts once
    assert not outcome.replayed
    assert PostedDocument.objects.filter(operation_key=key).count() >= 1
