"""S07 two-connection races with real commits (T13), on the S02 harness.

Each race uses two different document types, because two documents of one type already queue
on their number counter row and would pass without the lock under test (D02-32). Each test
names the lock it proves; the lock-removal experiments that made these tests fail are recorded
in docs/tasks/s07-cash/evidence/. ``second_was_blocked`` is timing evidence from this machine;
the outcomes asserted afterwards do not depend on timing. Nothing here says anything about
production load or about interleavings not tried.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from clinic.finance import cash
from clinic.finance.cash import ExpenseInput
from clinic.finance.models import (
    CashClose,
    CashCorrection,
    CashReceipt,
    CashTransfer,
    Expense,
    Payment,
)
from clinic.finance.testing import CashWorld, build_cash_world
from clinic.finance.tests.test_expenses import net
from clinic.identity.testing import Clock
from clinic.operations.testing import hold_then_race, lcu, random_tag
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.serial


@pytest.fixture
def committed_cash(committed_db: None, frozen_clock: Clock) -> CashWorld:
    return build_cash_world(frozen_clock.now())


def _code(error: BaseException | None) -> ErrorCode | None:
    return error.code if isinstance(error, ClinicError) else None


def fund(world: CashWorld, minor: int) -> None:
    cash.receive_cash(
        world.ctx(),
        key=uuid.uuid4(),
        cash_account_id=world.till.pk,
        amount=lcu(minor),
        reference_source="bill_book",
        reference=f"SYN-BB-{random_tag(8)}",
    )


def accrued(world: CashWorld, minor: int) -> Expense:
    outcome = cash.post_expense(
        world.ctx(),
        key=uuid.uuid4(),
        expense=ExpenseInput(world.utilities.pk, "SYN Power Company", lcu(minor)),
    )
    return Expense.objects.get(document_id=outcome.document_id)


def test_a_close_waits_for_a_payment_in_flight_and_expects_it(committed_cash: CashWorld) -> None:
    """Lock proved: the cash account row (``lock_accounts`` in the payment, FOR UPDATE in
    ``record_cash_close`` and in the ``clinic_close_expected`` trigger)."""
    world = committed_cash
    fund(world, 10_000)
    expense = accrued(world, 3_000)

    def pay() -> Any:
        return cash.pay_expense(
            world.ctx(),
            key=uuid.uuid4(),
            expense_id=expense.pk,
            cash_account_id=world.till.pk,
            amount=lcu(3_000),
        )

    def close() -> Any:
        return cash.record_cash_close(
            world.reviewer_ctx(),
            key=uuid.uuid4(),
            cash_account_id=world.till.pk,
            cutoff_date=world.at.date(),
            counted=lcu(7_000),
            evidence="SYN-SHEET-RACE",
        )

    race = hold_then_race(pay, close)
    assert race.first.error is None and race.second.error is None, race.second.error
    assert race.second_was_blocked
    row = CashClose.objects.get()
    # Expected includes the payment that was in flight when the close started.
    assert (row.expected_minor, row.variance_minor) == (7_000, 0)
    assert net(world.till.account) == 7_000


def test_two_payments_from_one_till_cannot_both_spend_the_same_cash(
    committed_cash: CashWorld,
) -> None:
    """Lock proved: the cash account row taken by ``lock_accounts`` before the balance check
    (``require_cash``); backstop: the deferred ``clinic_cash_not_negative`` trigger. Each of
    the two payments alone is covered; together they are not."""
    world = committed_cash
    fund(world, 1_000)
    expense = accrued(world, 700)

    def pay() -> Any:
        return cash.pay_expense(
            world.ctx(),
            key=uuid.uuid4(),
            expense_id=expense.pk,
            cash_account_id=world.till.pk,
            amount=lcu(700),
        )

    def move() -> Any:
        return cash.transfer_cash(
            world.reviewer_ctx(),
            key=uuid.uuid4(),
            source_id=world.till.pk,
            target_id=world.bank.pk,
            amount=lcu(600),
        )

    race = hold_then_race(pay, move)
    assert race.first.error is None
    assert race.second_was_blocked
    assert _code(race.second.error) is ErrorCode.INVALID_VALUE, race.second.error
    assert Payment.objects.count() == 1 and not CashTransfer.objects.exists()
    assert net(world.till.account) == 300


def test_one_external_reference_raced_into_two_documents_is_received_once(
    committed_cash: CashWorld,
) -> None:
    """Lock proved: the sales-receipt control account row (both documents credit it, so
    ``lock_accounts`` orders them). The advisory lock on the reference (namespace 2007, taken by
    the service and by the ``clinic_reference_once`` trigger) is NOT proved here: with only it
    removed the test still passes, because every command that takes it locks a shared control
    account first (gate G07-13). With both removed the trigger refuses at insert
    (IntegrityError), so the clean refusal fails. A receipt and a classification carry the same
    bill-book number at once."""
    world = committed_cash
    outcome = cash.receive_cash(
        world.ctx(), key=uuid.uuid4(), cash_account_id=world.till.pk, amount=lcu(400)
    )
    unclassified = CashReceipt.objects.get(document_id=outcome.document_id)

    def receive() -> Any:
        return cash.receive_cash(
            world.ctx(),
            key=uuid.uuid4(),
            cash_account_id=world.bank.pk,
            amount=lcu(900),
            reference_source="bill_book",
            reference="SYN-BB-RACE",
        )

    def classify() -> Any:
        return cash.classify_receipt(
            world.reviewer_ctx(),
            key=uuid.uuid4(),
            receipt_id=unclassified.pk,
            reference_source="bill_book",
            reference="syn-bb-race",
            reason="SYN found the bill",
        )

    race = hold_then_race(receive, classify)
    assert race.first.error is None
    assert race.second_was_blocked
    assert _code(race.second.error) is ErrorCode.INVALID_VALUE, race.second.error
    assert cash.current_class(unclassified) == "unclassified"
    assert CashReceipt.objects.filter(reference_key="syn-bb-race").count() == 1


def test_a_correction_waits_for_a_payment_in_flight_on_its_till(
    committed_cash: CashWorld,
) -> None:
    """Gate G07-06. Lock proved: the till's account row, taken by ``correct_cash`` before it
    reads the cash. A payment of 7.00 is in flight while the 6.00-short close is reviewed and
    corrected; the correction waits, then finds 3.00 recorded and refuses cleanly. Without the
    lock it would read 10.00 and the deferred trigger would refuse at commit instead. The
    correction is raced against a payment, not another correction, because two corrections
    would also queue on the shared correction control and the close row."""
    world = committed_cash
    fund(world, 1_000)
    expense = accrued(world, 700)
    closed = cash.record_cash_close(
        world.ctx(),
        key=uuid.uuid4(),
        cash_account_id=world.till.pk,
        cutoff_date=world.at.date(),
        counted=lcu(400),
        evidence="SYN-SHEET-RACE",
    )
    close_id = closed.result["close_id"]

    def pay() -> Any:
        return cash.pay_expense(
            world.ctx(),
            key=uuid.uuid4(),
            expense_id=expense.pk,
            cash_account_id=world.till.pk,
            amount=lcu(700),
        )

    def review_then_correct() -> Any:
        cash.review_cash_close(world.reviewer_ctx(), key=uuid.uuid4(), close_id=close_id)
        return cash.correct_cash(
            world.reviewer_ctx(),
            key=uuid.uuid4(),
            close_id=close_id,
            amount=lcu(600),
            reason="SYN shortfall",
            source="SYN-SHEET-RACE",
            expected_remaining=-600,
        )

    race = hold_then_race(pay, review_then_correct)
    assert race.first.error is None
    assert race.second_was_blocked
    assert _code(race.second.error) is ErrorCode.INVALID_VALUE, race.second.error
    assert not CashCorrection.objects.exists()
    assert net(world.till.account) == 300
