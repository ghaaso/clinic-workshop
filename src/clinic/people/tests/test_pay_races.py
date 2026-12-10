"""S08 two-connection races with real commits (T13, gate G07-20), on the S02 harness.

Each test names the lock it proves. Where two documents of one type race they also queue on
their number counter row (D02-32), so the lock under test is stated with that limit. The
lock-removal experiments are recorded in docs/tasks/s08-payroll/evidence/. ``second_was_blocked``
is timing evidence from this machine; the outcomes asserted afterwards do not depend on timing.
Nothing here says anything about production load or about interleavings not tried.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from clinic.finance import cash
from clinic.finance.models import CashClose, CashCorrection
from clinic.finance.testing import make_person
from clinic.identity.testing import Clock
from clinic.operations.reversal import reverse_document
from clinic.operations.testing import context_for, hold_then_race, lcu, random_tag
from clinic.people import accruals, payments
from clinic.people.models import PayAccrual, PayPayment
from clinic.people.testing import (
    PayWorld,
    accrue,
    balance,
    build_pay_world,
    correct,
    draft_accrual,
)
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.serial


@pytest.fixture
def committed_pay(committed_db: None, frozen_clock: Clock) -> PayWorld:
    return build_pay_world(frozen_clock.now())


def _code(error: BaseException | None) -> ErrorCode | None:
    return error.code if isinstance(error, ClinicError) else None


def _payment(world: PayWorld, accrual: PayAccrual, minor: int) -> Any:
    def run() -> Any:
        return payments.record_payment(
            world.ctx(world.payer),
            key=uuid.uuid4(),
            employee_id=accrual.employee_id,
            cash_account_id=world.salary.pk,
            allocations=[(accrual.pk, lcu(minor))],
        )

    return run


def test_a_close_of_the_salary_account_waits_for_a_pay_payment_and_expects_it(
    committed_pay: PayWorld,
) -> None:
    """G07-20. Lock proved: the salary account's ledger account row, taken by
    ``cash.lock_accounts`` in the pay payment (and again inside ``pay_out``) and FOR UPDATE by
    ``record_cash_close``. The close counts 800.00 while a 200.00 payment is in flight; it waits
    and expects 800.00, so no false variance appears."""
    world = committed_pay
    world.fund(100_000)
    accrual = accrue(world, 30_000)

    def close() -> Any:
        return cash.record_cash_close(
            world.cash.reviewer_ctx(),
            key=uuid.uuid4(),
            cash_account_id=world.salary.pk,
            cutoff_date=world.at.date(),
            counted=lcu(80_000),
            evidence="SYN-SHEET-PAYRACE",
        )

    race = hold_then_race(_payment(world, accrual, 20_000), close)
    assert race.first.error is None and race.second.error is None, race.second.error
    assert race.second_was_blocked
    row = CashClose.objects.get(cash_account=world.salary)
    assert (row.expected_minor, row.variance_minor) == (80_000, 0)
    assert cash.recorded_balance(world.salary) == 80_000


def test_a_correction_of_the_salary_account_waits_for_a_pay_payment(
    committed_pay: PayWorld,
) -> None:
    """G07-20. Lock proved: the salary account's ledger account row, taken by the pay payment
    and by ``correct_cash`` before it reads the cash. A 7.00 payment is in flight while the
    6.00-short close is reviewed and corrected; the correction waits, then finds 3.00 recorded
    and refuses cleanly (as S07's till race, on the salary path)."""
    world = committed_pay
    world.fund(1_000)
    accrual = accrue(world, 700)
    closed = cash.record_cash_close(
        world.cash.ctx(),
        key=uuid.uuid4(),
        cash_account_id=world.salary.pk,
        cutoff_date=world.at.date(),
        counted=lcu(400),
        evidence="SYN-SHEET-PAYRACE",
    )
    close_id = closed.result["close_id"] if closed.result else CashClose.objects.get().pk

    def review_then_correct() -> Any:
        cash.review_cash_close(world.cash.reviewer_ctx(), key=uuid.uuid4(), close_id=close_id)
        return cash.correct_cash(
            world.cash.reviewer_ctx(),
            key=uuid.uuid4(),
            close_id=close_id,
            amount=lcu(600),
            reason="SYN shortfall",
            source="SYN-SHEET-PAYRACE",
            expected_remaining=-600,
        )

    race = hold_then_race(_payment(world, accrual, 700), review_then_correct)
    assert race.first.error is None, race.first.error
    assert race.second_was_blocked
    assert _code(race.second.error) is ErrorCode.INVALID_VALUE, race.second.error
    assert not CashCorrection.objects.exists()
    assert cash.recorded_balance(world.salary) == 300
    assert accruals.figures(accrual).due == 0


def test_two_approvals_of_one_draft_post_it_once(committed_pay: PayWorld) -> None:
    """Lock proved: the draft row (``drafts.lock_draft``, FOR UPDATE), taken first by every
    approval; the second finds the draft posted and gets VERSION_CONFLICT. Both are PAC
    documents, so they also queue on the PAC counter row (D02-32), and the unique source of a
    posted document backs the lock."""
    world = committed_pay
    draft = draft_accrual(world, 30_000)

    def approve() -> Any:
        return accruals.approve(
            world.ctx(world.approver), key=uuid.uuid4(), accrual_id=draft.pk, version=draft.version
        )

    race = hold_then_race(approve, approve)
    assert race.first.error is None
    assert race.second_was_blocked
    assert _code(race.second.error) is ErrorCode.VERSION_CONFLICT, race.second.error
    assert PayAccrual.objects.filter(status="posted").count() == 1
    assert balance("payroll_expense") == 30_000


def test_a_reduction_waits_for_a_payment_and_never_goes_below_what_was_paid(
    committed_pay: PayWorld,
) -> None:
    """Lock named: the accrual's chain lock (the original row, FOR NO KEY UPDATE), taken first by
    the pay payment before it reads what is due and by the correction before it reads what is
    unpaid. Two more locks back it: the payroll payable account row (both lock it) and the
    obligation rows (the correction locks them FOR UPDATE before reading what is unpaid; the
    ledger's allocation locks them too). The lock-removal experiments E1, E3 and E5 showed each
    alone keeps this outcome, so this test proves the three together, not the chain lock alone.
    A 250.00 payment is in flight while a correction reduces 300.00 to 100.00: the correction
    waits, then finds 50.00 unpaid and refuses. Never an employee debt."""
    world = committed_pay
    world.fund(100_000)
    accrual = accrue(world, 30_000)
    reduction = accruals.start_correction(
        world.authority(world.maker), accrual_id=accrual.pk, base=lcu(10_000), reason="SYN fix"
    )

    def approve_reduction() -> Any:
        return accruals.approve(
            world.ctx(world.approver),
            key=uuid.uuid4(),
            accrual_id=reduction.pk,
            version=reduction.version,
        )

    race = hold_then_race(_payment(world, accrual, 25_000), approve_reduction)
    assert race.first.error is None, race.first.error
    assert race.second_was_blocked
    assert _code(race.second.error) is ErrorCode.INVALID_VALUE, race.second.error
    figures = accruals.figures(accrual)
    assert (figures.approved, figures.paid, figures.due) == (30_000, 25_000, 5_000)
    assert balance("payroll_expense") == 30_000 and balance("payroll_payable") == -5_000


def test_a_payment_waits_for_a_reduction_and_pays_at_most_the_new_due(
    committed_pay: PayWorld,
) -> None:
    """The same chain lock the other way round: the reduction to 100.00 commits first, so the
    250.00 payment that waited for it finds 100.00 due and is refused without amounts."""
    world = committed_pay
    world.fund(100_000)
    accrual = accrue(world, 30_000)
    reduction = accruals.start_correction(
        world.authority(world.maker), accrual_id=accrual.pk, base=lcu(10_000), reason="SYN fix"
    )

    def approve_reduction() -> Any:
        return accruals.approve(
            world.ctx(world.approver),
            key=uuid.uuid4(),
            accrual_id=reduction.pk,
            version=reduction.version,
        )

    race = hold_then_race(approve_reduction, _payment(world, accrual, 25_000))
    assert race.first.error is None, race.first.error
    assert race.second_was_blocked
    assert _code(race.second.error) is ErrorCode.ALLOCATION_EXCEEDS_DUE, race.second.error
    assert not PayPayment.objects.exists()
    figures = accruals.figures(accrual)
    assert (figures.approved, figures.due) == (10_000, 10_000)


def _reviewer_reversal(world: PayWorld, document_id: Any) -> Any:
    reviewer = make_person(
        f"syn-race-reviewer-{random_tag(6)}",
        ["payroll.read", "payroll.approve", "audit.read"],
        world.at,
    )

    def run() -> Any:
        return reverse_document(
            context_for(reviewer, world.at),
            key=uuid.uuid4(),
            document_id=document_id,
            reason="SYN posted in error",
        )

    return run


def _chain_with_pending_correction(world: PayWorld) -> tuple[PayAccrual, PayAccrual, PayAccrual]:
    """300.00 accrued, corrected to 350.00 (v2), and a draft v3 to 450.00 prepared from v2."""
    accrual = accrue(world, 30_000)
    v2 = correct(world, accrual, 35_000)
    v3 = accruals.start_correction(
        world.authority(world.maker), accrual_id=accrual.pk, base=lcu(45_000), reason="SYN raise"
    )
    return accrual, v2, v3


def test_a_correction_waits_for_a_reversal_of_the_version_it_replaces(
    committed_pay: PayWorld,
) -> None:
    """Review round 1, finding 1; gate G08-05. Lock proved: the replaced version's document row,
    held FOR UPDATE by the reversal from its first statement and taken FOR KEY SHARE by the
    correction right after the chain lock (``accruals.lock_version_documents``), before it reads
    what stands or locks an account. The reversal of v2 commits first; the waiting approval of v3
    reads it and refuses (VERSION_CONFLICT). The lock-removal experiment E7 shows what happens
    without this lock."""
    world = committed_pay
    accrual, v2, v3 = _chain_with_pending_correction(world)

    def approve_v3() -> Any:
        return accruals.approve(
            world.ctx(world.approver), key=uuid.uuid4(), accrual_id=v3.pk, version=v3.version
        )

    race = hold_then_race(_reviewer_reversal(world, v2.posted_document_id), approve_v3)
    assert race.first.error is None, race.first.error
    assert race.second_was_blocked
    assert _code(race.second.error) is ErrorCode.VERSION_CONFLICT, race.second.error
    figures = accruals.figures(accrual)
    assert (figures.approved, figures.due) == (30_000, 30_000)
    assert balance("payroll_expense") == 30_000 and balance("payroll_payable") == -30_000


def test_a_reversal_waits_for_a_correction_and_finds_it_relies_on_the_version(
    committed_pay: PayWorld,
) -> None:
    """The same row the other way round: the approval of v3 holds KEY SHARE on v2's document
    from before its account locks; the reversal of v2 waits at its first statement (FOR UPDATE
    on that row), then finds v3 relying on it (DEPENDENT_POSTINGS)."""
    world = committed_pay
    accrual, v2, v3 = _chain_with_pending_correction(world)

    def approve_v3() -> Any:
        return accruals.approve(
            world.ctx(world.approver), key=uuid.uuid4(), accrual_id=v3.pk, version=v3.version
        )

    race = hold_then_race(approve_v3, _reviewer_reversal(world, v2.posted_document_id))
    assert race.first.error is None, race.first.error
    assert race.second_was_blocked
    assert _code(race.second.error) is ErrorCode.DEPENDENT_POSTINGS, race.second.error
    figures = accruals.figures(accrual)
    assert (figures.approved, figures.due) == (45_000, 45_000)
    assert balance("payroll_expense") == 45_000


def test_a_payment_waits_for_a_reversal_of_its_accrual_and_refuses(
    committed_pay: PayWorld,
) -> None:
    """Gate G08-06. Lock proved: the accrual's document row, held FOR UPDATE by the reversal and
    taken FOR KEY SHARE by the payment right after the chain lock, before it reads what is due
    or locks an account (``accruals.lock_version_documents``). The payment waits, reads the
    reversal and refuses; it never waited on an account the reversal needs, so no deadlock."""
    world = committed_pay
    world.fund(100_000)
    accrual = accrue(world, 30_000)
    race = hold_then_race(
        _reviewer_reversal(world, accrual.posted_document_id), _payment(world, accrual, 10_000)
    )
    assert race.first.error is None, race.first.error
    assert race.second_was_blocked
    assert _code(race.second.error) is ErrorCode.INVALID_VALUE, race.second.error
    assert not PayPayment.objects.exists()
    assert balance("payroll_expense") == 0 and cash.recorded_balance(world.salary) == 100_000


def test_a_reversal_waits_for_a_payment_of_its_accrual_and_finds_it_allocated(
    committed_pay: PayWorld,
) -> None:
    """The same row the other way round: the payment holds KEY SHARE on the accrual's document;
    the reversal waits, then finds the payment's allocation relying on it (DEPENDENT_POSTINGS)."""
    world = committed_pay
    world.fund(100_000)
    accrual = accrue(world, 30_000)
    race = hold_then_race(
        _payment(world, accrual, 10_000), _reviewer_reversal(world, accrual.posted_document_id)
    )
    assert race.first.error is None, race.first.error
    assert race.second_was_blocked
    assert _code(race.second.error) is ErrorCode.DEPENDENT_POSTINGS, race.second.error
    figures = accruals.figures(accrual)
    assert (figures.approved, figures.paid, figures.due) == (30_000, 10_000, 20_000)


def test_a_reduction_waits_for_a_reversal_of_the_accrual_it_reduces(
    committed_pay: PayWorld,
) -> None:
    """Gate G08-06: a reduction allocating against v1's obligation and a reversal of v1. Lock
    proved: v1's document row (FOR UPDATE by the reversal, FOR KEY SHARE by the correction before
    its accounts). The reduction waits, finds nothing standing and refuses."""
    world = committed_pay
    accrual = accrue(world, 30_000)
    reduction = accruals.start_correction(
        world.authority(world.maker), accrual_id=accrual.pk, base=lcu(10_000), reason="SYN fix"
    )

    def approve_reduction() -> Any:
        return accruals.approve(
            world.ctx(world.approver),
            key=uuid.uuid4(),
            accrual_id=reduction.pk,
            version=reduction.version,
        )

    race = hold_then_race(_reviewer_reversal(world, accrual.posted_document_id), approve_reduction)
    assert race.first.error is None, race.first.error
    assert race.second_was_blocked
    assert _code(race.second.error) is ErrorCode.INVALID_VALUE, race.second.error
    assert balance("payroll_expense") == 0 and balance("payroll_payable") == 0


def test_a_reversal_waits_for_a_reduction_of_the_accrual(committed_pay: PayWorld) -> None:
    """The other way round: the reduction commits; the reversal of v1 waits for it, then finds
    the reduction relying on v1 (DEPENDENT_POSTINGS)."""
    world = committed_pay
    accrual = accrue(world, 30_000)
    reduction = accruals.start_correction(
        world.authority(world.maker), accrual_id=accrual.pk, base=lcu(10_000), reason="SYN fix"
    )

    def approve_reduction() -> Any:
        return accruals.approve(
            world.ctx(world.approver),
            key=uuid.uuid4(),
            accrual_id=reduction.pk,
            version=reduction.version,
        )

    race = hold_then_race(approve_reduction, _reviewer_reversal(world, accrual.posted_document_id))
    assert race.first.error is None, race.first.error
    assert race.second_was_blocked
    assert _code(race.second.error) is ErrorCode.DEPENDENT_POSTINGS, race.second.error
    assert accruals.figures(accrual).approved == 10_000
    assert balance("payroll_expense") == 10_000
