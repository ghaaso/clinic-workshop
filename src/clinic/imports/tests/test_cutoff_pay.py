"""Pay opening cutoff guards and paying opening pay obligations (wave board G10-20; D10-40,
D08-25; T11).

A pay opening (cutoff 2 November 2026; the clock's business date is 3 November) is the staff
record's unpaid pay at the end of the cutoff date: an accrual for a period starting on or
before it, and a payment posted or paid on or before it, would count that pay twice. Its
obligation is paid through S08's payment command. Every person, amount and account is
synthetic (LCU/2).
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import date, timedelta
from typing import Any

import pytest
from django.db import IntegrityError, transaction

from clinic.finance import cash
from clinic.finance.models import Allocation, Journal, JournalLine, Obligation, Payment, Settlement
from clinic.finance.testing import build_cash_world
from clinic.identity.models import User
from clinic.identity.permissions import Authority
from clinic.imports import staging
from clinic.imports.models import CashOpening, PayOpening
from clinic.imports.testing import CUTOFF, ImportWorld, balance, cash_row, make_person, pay_row
from clinic.operations import cutoffs, faults, periods
from clinic.operations.kernel import Outcome
from clinic.operations.models import AuditEvent, DocumentCounter, OperationRecord, PostedDocument
from clinic.operations.reversal import reverse_document
from clinic.operations.testing import lcu, random_tag
from clinic.people import accruals, payments, staff
from clinic.people.models import PayAccrual, PayOpeningLine, PayPayment, PayPaymentLine
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db

DAY_AFTER = date(2026, 11, 3)
ON_OR_BEFORE = ("On or before the opening's cutoff.",)


def open_pay(w: ImportWorld, employee: Any, minor: int = 10000) -> PayOpening:
    w.run(
        "pay",
        [pay_row(f"SYN-P-{random_tag()}", employee.staff_code, f"{minor / 100:.2f}")],
        {"rows": 1, "amount_minor": minor},
    )
    return PayOpening.objects.get(employee=employee, document__reversed_by__isnull=True)


def fund_salary(w: ImportWorld, minor: int = 90000) -> None:
    w.run(
        "cash",
        [cash_row(f"SYN-C-{random_tag()}", w.salary.account.code, f"{minor / 100:.2f}")],
        {"rows": 1, "amount_minor": minor},
    )


def fund_by_receipt(w: ImportWorld, minor: int = 90000) -> None:
    """Fund the salary account without a cash opening, so a payment dated on the pay
    opening's cutoff reaches the pay guard rather than the cash one. S07's world supplies the
    receipt control account the receipt needs."""
    build_cash_world(w.at)
    cashier = make_person(f"syn-cashier-{random_tag()}", ["money.receive", "cash.full"], w.at)
    cash.receive_cash(
        w.ctx(cashier), key=uuid.uuid4(), cash_account_id=w.salary.pk, amount=lcu(minor),
        received_date=date(2026, 10, 1), posting_date=date(2026, 10, 1),
    )  # fmt: skip


def payer(w: ImportWorld) -> User:
    return make_person(
        f"syn-payer-{random_tag()}", ["payroll.read", "payroll.pay", "cash.full"], w.at
    )


def accrue(w: ImportWorld, employee: Any, start: date, end: date, minor: int) -> PayAccrual:
    maker = w.authority(w.preparer)
    period = staff.add_period(maker, employee_id=employee.pk, start=start, end=end)
    draft = accruals.start_accrual(
        maker, period_id=period.pk, base=lcu(minor), source_reference=f"SYN-SHEET-{start}"
    )
    draft.refresh_from_db()
    accruals.approve(w.ctx(), key=uuid.uuid4(), accrual_id=draft.pk, version=draft.version)
    draft.refresh_from_db()
    return draft


def pay_opening(
    w: ImportWorld, who: User, opening: PayOpening, minor: int, **options: Any
) -> Outcome:
    return payments.record_payment(
        w.ctx(who),
        key=options.pop("key", None) or uuid.uuid4(),
        employee_id=opening.employee_id,
        cash_account_id=w.salary.pk,
        allocations=options.pop("allocations", []),
        openings=[(opening.obligation_id, lcu(minor))],
        **options,
    )


def reader(w: ImportWorld) -> Authority:
    """``payroll.read`` and ``cash.full``: what reading opening obligations needs (GC-13)."""
    return w.authority(payer(w))


def due(w: ImportWorld, opening: PayOpening) -> int:
    return next(
        row.due
        for row in payments.opening_obligations(reader(w), opening.employee)
        if row.obligation.pk == opening.obligation_id
    )


# --- accruals and corrections -----------------------------------------------------------------


def test_an_accrual_for_a_period_starting_on_the_cutoff_is_refused(w: ImportWorld) -> None:
    open_pay(w, w.employee)
    maker = w.authority(w.preparer)
    for start in (CUTOFF, date(2026, 10, 1)):
        period = staff.add_period(maker, employee_id=w.employee.pk, start=start, end=start)
        with pytest.raises(ClinicError) as refused:
            accruals.start_accrual(
                maker, period_id=period.pk, base=lcu(30000), source_reference=f"SYN-{start}"
            )
        assert dict(refused.value.field_errors) == {"period": ON_OR_BEFORE}
    # The day after the cutoff is the first period the opening does not contain.
    accrue(w, w.employee, DAY_AFTER, date(2026, 11, 30), 30000)
    # Another staff record has no opening: nothing changes for it.
    accrue(w, w.other_employee, date(2026, 10, 1), date(2026, 10, 31), 30000)


def test_a_draft_made_before_the_opening_is_refused_at_approval(w: ImportWorld) -> None:
    """Drafts do not stop an opening (only posted pay does), so the approval refuses: a pay
    opening and an accrual of a period it contains never coexist, in either order."""
    maker = w.authority(w.preparer)
    october = staff.add_period(
        maker, employee_id=w.employee.pk, start=date(2026, 10, 1), end=date(2026, 10, 31)
    )
    draft = accruals.start_accrual(
        maker, period_id=october.pk, base=lcu(30000), source_reference="SYN-SHEET-OCT"
    )
    open_pay(w, w.employee)
    draft.refresh_from_db()
    with pytest.raises(ClinicError) as refused:
        accruals.approve(w.ctx(), key=uuid.uuid4(), accrual_id=draft.pk, version=draft.version)
    assert "opening unpaid pay" in refused.value.message
    draft.refresh_from_db()
    assert draft.status == "draft"
    assert balance("payroll_expense") == 0


def test_an_accrual_first_then_the_opening_is_refused(w: ImportWorld) -> None:
    """The other order is S10's rule (D10-14), kept: a posted accrual of a period starting on
    or before the cutoff refuses the opening at validation."""
    accrue(w, w.employee, date(2026, 10, 1), date(2026, 10, 31), 30000)
    batch = w.stage("pay", [pay_row("SYN-P1", w.employee.staff_code, "100.00")])
    assert w.validate(batch) == {"rejected": 1}


def test_a_payment_dated_before_the_cutoff_refuses_the_opening(w: ImportWorld) -> None:
    """New in S10's posting (D10-40): a standing pay payment posted or paid on or before the
    cutoff is in the opening's unpaid figure already, so the opening is refused."""
    fund_by_receipt(w)
    accrual = accrue(w, w.employee, DAY_AFTER, date(2026, 11, 30), 30000)
    payments.record_payment(
        w.ctx(payer(w)), key=uuid.uuid4(), employee_id=w.employee.pk,
        cash_account_id=w.salary.pk, allocations=[(accrual.pk, lcu(1000))], paid_date=CUTOFF,
    )  # fmt: skip
    batch = w.stage("pay", [pay_row("SYN-P1", w.employee.staff_code, "100.00")])
    w.validate(batch)
    w.submit(batch)
    w.approve(batch, {"rows": 1, "amount_minor": 10000})
    with pytest.raises(ClinicError) as refused:
        w.post(batch)
    assert "would count pay already recorded" in refused.value.message
    assert not PayOpening.objects.filter(employee=w.employee).exists()


def test_a_correction_is_refused_when_posted_on_the_cutoff(w: ImportWorld) -> None:
    """A correction of an accrual for a period after the cutoff cannot be posted on the cutoff
    date: S08's own rule (a correction is posted on or after the version it replaces, G08-09)
    refuses it. The cutoff guard after the payroll payable lock (``corrections.py``) is defence
    in depth, unreachable today: a correction's original is never before the cutoff, so S08's
    rule always answers first (root gate GC-10; the database trigger is tested below)."""
    accrual = accrue(w, w.employee, DAY_AFTER, date(2026, 11, 30), 30000)
    open_pay(w, w.employee)
    draft = accruals.start_correction(
        w.authority(w.preparer), accrual_id=accrual.pk, base=lcu(31000), reason="SYN raise"
    )
    draft.refresh_from_db()
    with pytest.raises(ClinicError) as refused:
        accruals.approve(
            w.ctx(), key=uuid.uuid4(), accrual_id=draft.pk, version=draft.version,
            posting_date=CUTOFF,
        )  # fmt: skip
    assert dict(refused.value.field_errors) == {
        "posting_date": ("A correction is posted on or after the version it replaces.",)
    }
    accruals.approve(w.ctx(), key=uuid.uuid4(), accrual_id=draft.pk, version=draft.version)


# --- paying the opening -----------------------------------------------------------------------


def test_t11_opening_first_then_accrue_300_pay_200_and_the_opening_100(w: ImportWorld) -> None:
    opening = open_pay(w, w.employee, 10000)
    fund_salary(w)
    accrual = accrue(w, w.employee, DAY_AFTER, date(2026, 11, 30), 30000)
    who = payer(w)
    pay_opening(w, who, opening, 10000, allocations=[(accrual.pk, lcu(20000))])
    figures = accruals.figures(accrual)
    assert (figures.approved, figures.paid, figures.due) == (30000, 20000, 10000)
    assert due(w, opening) == 0
    # Current-period expense is the accrual alone, never 400; payable: 100 + 300 - 300 paid.
    assert balance("payroll_expense") == 30000
    assert balance("payroll_payable") == -10000
    record = PayPayment.objects.get()
    assert record.amount_minor == 30000
    assert list(PayOpeningLine.objects.values_list("amount_minor", flat=True)) == [10000]
    assert list(PayPaymentLine.objects.values_list("amount_minor", flat=True)) == [20000]


def test_t11_accrual_first_then_the_opening_then_two_payments(w: ImportWorld) -> None:
    fund_salary(w)
    accrual = accrue(w, w.employee, DAY_AFTER, date(2026, 11, 30), 30000)
    opening = open_pay(w, w.employee, 10000)
    who = payer(w)
    payments.record_payment(
        w.ctx(who), key=uuid.uuid4(), employee_id=w.employee.pk, cash_account_id=w.salary.pk,
        allocations=[(accrual.pk, lcu(20000))],
    )  # fmt: skip
    pay_opening(w, who, opening, 4000)
    pay_opening(w, who, opening, 6000)
    assert due(w, opening) == 0
    assert accruals.figures(accrual).due == 10000
    assert balance("payroll_expense") == 30000
    assert balance("payroll_payable") == -10000


def test_an_opening_obligation_is_never_overpaid(w: ImportWorld) -> None:
    opening = open_pay(w, w.employee, 10000)
    fund_salary(w)
    who = payer(w)
    with pytest.raises(ClinicError) as over:
        pay_opening(w, who, opening, 10001)
    assert over.value.code is ErrorCode.ALLOCATION_EXCEEDS_DUE
    pay_opening(w, who, opening, 6000)
    with pytest.raises(ClinicError) as again:
        pay_opening(w, who, opening, 4001)
    assert again.value.code is ErrorCode.ALLOCATION_EXCEEDS_DUE
    assert due(w, opening) == 4000


def test_a_payment_on_the_cutoff_is_refused_and_the_day_after_posts(w: ImportWorld) -> None:
    """Funded by a receipt, not a cash opening, so the pay guard alone refuses (root gate
    GC-09: with a salary account opening at the same cutoff the cash guard refused too)."""
    opening = open_pay(w, w.employee, 10000)
    fund_by_receipt(w)
    who = payer(w)
    for dates in ({"paid_date": CUTOFF}, {"posting_date": CUTOFF, "paid_date": CUTOFF}):
        with pytest.raises(ClinicError) as refused:
            pay_opening(w, who, opening, 1000, **dates)
        assert dict(refused.value.field_errors) == {"paid_date": ON_OR_BEFORE}
    pay_opening(w, who, opening, 1000, paid_date=DAY_AFTER)
    assert due(w, opening) == 9000


def test_only_the_salary_account_by_another_person_for_the_same_employee(w: ImportWorld) -> None:
    fund_salary(w)
    who = payer(w)
    linked = staff.create_employee(
        Authority(w.setup, mfa_verified=True, at=w.at), staff_code="SYN-EMP-PAYER",
        label="SYN Staff Payer", person_id=who.pk,
    )  # fmt: skip
    own = open_pay(w, linked, 5000)
    with pytest.raises(ClinicError) as own_pay:
        pay_opening(w, who, own, 1000)
    assert own_pay.value.code is ErrorCode.FORBIDDEN
    other = open_pay(w, w.other_employee, 5000)
    # Another employee's opening obligation is not one of this person's.
    with pytest.raises(ClinicError) as not_theirs:
        payments.record_payment(
            w.ctx(who), key=uuid.uuid4(), employee_id=w.employee.pk,
            cash_account_id=w.salary.pk, allocations=[],
            openings=[(other.obligation_id, lcu(1000))],
        )  # fmt: skip
    assert dict(not_theirs.value.field_errors) == {
        "opening": ("Choose one of this person's listed opening balances.",)
    }
    # The till is not a salary account: pay is paid only from one (D08-11).
    with pytest.raises(ClinicError):
        payments.record_payment(
            w.ctx(who), key=uuid.uuid4(), employee_id=w.other_employee.pk,
            cash_account_id=w.till.pk, allocations=[],
            openings=[(other.obligation_id, lcu(1000))],
        )  # fmt: skip
    # Without cash.full the kernel refuses before anything is read.
    plain = make_person(f"syn-plain-{random_tag()}", ["payroll.read", "payroll.pay"], w.at)
    with pytest.raises(ClinicError) as forbidden:
        pay_opening(w, plain, other, 1000)
    assert forbidden.value.code is ErrorCode.FORBIDDEN
    assert due(w, other) == 5000


def test_the_salary_account_must_hold_the_cash(w: ImportWorld) -> None:
    opening = open_pay(w, w.employee, 10000)
    fund_salary(w, 5000)
    with pytest.raises(ClinicError) as short:
        pay_opening(w, payer(w), opening, 6000)
    assert "does not cover this" in short.value.message


def test_reversing_the_opening_is_refused_while_a_payment_stands_then_lifts_the_guard(
    w: ImportWorld,
) -> None:
    opening = open_pay(w, w.employee, 10000)
    fund_salary(w)
    paid = pay_opening(w, payer(w), opening, 4000)
    with pytest.raises(ClinicError) as blocked:
        reverse_document(
            w.ctx(w.second_reviewer), key=uuid.uuid4(), document_id=opening.document_id,
            reason="SYN wrong file",
        )  # fmt: skip
    assert blocked.value.code is ErrorCode.DEPENDENT_POSTINGS
    # Reversing the payment releases its allocation and is not refused by the guard.
    reverser = make_person(
        f"syn-reverser-{random_tag()}",
        ["payroll.read", "payroll.pay", "cash.full", "audit.read"],
        w.at,
    )
    reverse_document(
        w.ctx(reverser), key=uuid.uuid4(), document_id=paid.document_id,
        reason="SYN wrong payment",
    )  # fmt: skip
    assert due(w, opening) == 10000
    reverse_document(
        w.ctx(w.second_reviewer), key=uuid.uuid4(), document_id=opening.document_id,
        reason="SYN wrong file",
    )  # fmt: skip
    assert payments.opening_obligations(reader(w), w.employee) == []
    # The guard is lifted: October can be accrued now.
    accrue(w, w.employee, date(2026, 10, 1), date(2026, 10, 31), 30000)
    with pytest.raises(ClinicError):
        pay_opening(w, payer(w), opening, 1000)


def test_a_closed_period_refuses_paying_an_opening(w: ImportWorld) -> None:
    opening = open_pay(w, w.employee, 10000)
    fund_salary(w)
    later = w.at + timedelta(days=2)
    closer = make_person("syn-pay-closer", ["cash.close"], later)
    periods.close_period(
        Authority(closer, mfa_verified=True, at=later), through=date(2026, 11, 4),
        reason="SYN month end",
    )  # fmt: skip
    with pytest.raises(ClinicError) as refused:
        payments.record_payment(
            w.ctx(payer(w), at=later), key=uuid.uuid4(), employee_id=w.employee.pk,
            cash_account_id=w.salary.pk, allocations=[],
            openings=[(opening.obligation_id, lcu(1000))], posting_date=date(2026, 11, 4),
        )  # fmt: skip
    assert refused.value.code is ErrorCode.PERIOD_CLOSED
    assert due(w, opening) == 10000


COUNTED = (
    PostedDocument, Journal, JournalLine, Obligation, Settlement, Allocation, Payment,
    PayPayment, PayPaymentLine, PayOpeningLine, OperationRecord, DocumentCounter,
)  # fmt: skip


def _counts() -> dict[str, Any]:
    found: dict[str, Any] = {model.__name__: model.objects.count() for model in COUNTED}
    found["audit ok"] = AuditEvent.objects.filter(outcome="ok").count()
    return found


class _Rollback(Exception):
    pass


def _reached(command: Callable[[uuid.UUID], Any]) -> list[str]:
    names: list[str] = []
    try:
        with transaction.atomic(), faults.inject(names.append):
            command(uuid.uuid4())
            raise _Rollback
    except _Rollback:
        pass
    return names


def test_a_fault_at_any_checkpoint_of_paying_an_opening_leaves_no_trace(w: ImportWorld) -> None:
    opening = open_pay(w, w.employee, 10000)
    fund_salary(w)
    accrual = accrue(w, w.employee, DAY_AFTER, date(2026, 11, 30), 30000)
    who = payer(w)

    def command(key: uuid.UUID) -> Outcome:
        return pay_opening(w, who, opening, 2500, key=key, allocations=[(accrual.pk, lcu(500))])

    checkpoints = _reached(command)
    assert "after_pay_payment" in checkpoints
    before = _counts()
    for checkpoint in sorted(set(checkpoints)):
        key = uuid.uuid4()
        with pytest.raises(faults.InjectedFault), faults.inject(faults.fail_at(checkpoint)):
            command(key)
        assert _counts() == before, checkpoint
        assert due(w, opening) == 10000, checkpoint
        assert not OperationRecord.objects.filter(pk=key).exists(), checkpoint
    final = uuid.uuid4()
    command(final)
    assert due(w, opening) == 7500
    assert accruals.figures(accrual).due == 29500
    # The same key replays the first result and pays nothing more.
    replay = command(final)
    assert getattr(replay, "replayed", False)
    assert due(w, opening) == 7500


# --- the database, around the services ---------------------------------------------------------


def test_the_database_refuses_an_accrual_and_a_payment_around_the_service(
    w: ImportWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    opening = open_pay(w, w.employee, 10000)
    fund_by_receipt(w)
    maker = w.authority(w.preparer)
    october = staff.add_period(
        maker, employee_id=w.employee.pk, start=date(2026, 10, 1), end=date(2026, 10, 31)
    )
    monkeypatch.setattr(cutoffs, "refuse_on_or_before", lambda *args, **kwargs: None)
    draft = accruals.start_accrual(
        maker, period_id=october.pk, base=lcu(30000), source_reference="SYN-SHEET-OCT"
    )
    draft.refresh_from_db()
    with pytest.raises(IntegrityError, match="pay opening of this staff record already contains"):
        accruals.approve(w.ctx(), key=uuid.uuid4(), accrual_id=draft.pk, version=draft.version)
    with pytest.raises(IntegrityError, match="pay opening of this staff record already contains"):
        pay_opening(w, payer(w), opening, 1000, paid_date=CUTOFF)


def test_the_database_refuses_an_opening_after_an_accrual_around_the_service(
    w: ImportWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    batch = w.stage("pay", [pay_row("SYN-P1", w.employee.staff_code, "100.00")])
    w.validate(batch)
    w.submit(batch)
    w.approve(batch, {"rows": 1, "amount_minor": 10000})
    accrue(w, w.employee, date(2026, 10, 1), date(2026, 10, 31), 30000)
    monkeypatch.setattr(staging, "_standing", lambda ids: set())
    with pytest.raises(IntegrityError, match="already recorded on or before"):
        w.post(batch)


@pytest.fixture
def w(import_world: ImportWorld) -> ImportWorld:
    return import_world


def test_a_pay_period_never_runs_across_the_opening_cutoff(w: ImportWorld) -> None:
    """Review round 1 (R1-3): a period starting on or before the cutoff and ending after it could
    never be accrued and would block the days after it. Both orders are refused."""
    maker = w.authority(w.preparer)
    # A recorded period across the cutoff refuses the opening (S10, the other order): at
    # validation, and at posting when the period was recorded after validation. The message
    # names the way out, since recorded periods do not change (GC-11).
    batch = w.stage("pay", [pay_row("SYN-P-X", w.other_employee.staff_code, "50.00")])
    w.validate(batch)
    w.submit(batch)
    w.approve(batch, {"rows": 1, "amount_minor": 5000})
    staff.add_period(
        maker, employee_id=w.other_employee.pk, start=date(2026, 10, 15), end=date(2026, 11, 14)
    )
    way_out = (
        "A recorded pay period of this staff record, 2026-10-15 to 2026-11-14, runs across the "
        "cutoff, and recorded periods do not change. Use its last day, or the day before it "
        "starts, as the cutoff."
    )
    with pytest.raises(ClinicError) as across:
        w.post(batch)
    assert way_out in across.value.message
    assert "would count pay already recorded" not in across.value.message
    again = w.stage("pay", [pay_row("SYN-P-Y", w.other_employee.staff_code, "50.00")])
    assert w.validate(again) == {"rejected": 1}
    assert way_out in " ".join(staging.rows_of(again, ["rejected"])[0].errors)
    # With the opening first, such a period is refused; one starting the day after is not.
    open_pay(w, w.employee)
    with pytest.raises(ClinicError) as refused:
        staff.add_period(
            maker, employee_id=w.employee.pk, start=date(2026, 10, 15), end=date(2026, 11, 14)
        )
    assert "runs across the opening unpaid pay's cutoff 2026-11-02" in refused.value.message
    staff.add_period(maker, employee_id=w.employee.pk, start=DAY_AFTER, end=date(2026, 11, 30))
    staff.add_period(
        maker, employee_id=w.employee.pk, start=date(2026, 10, 1), end=date(2026, 10, 31)
    )


# --- one cutoff for pay and the salary accounts (root gate round 1, GC-08, GC-12) ---------------


def _approved(w: ImportWorld, target: str, rows: list[dict[str, str]], control: dict[str, Any],
              cutoff: date) -> Any:  # fmt: skip
    batch = w.stage(target, rows, cutoff=cutoff)
    assert w.validate(batch).get("rejected", 0) == 0
    w.submit(batch)
    w.approve(batch, control)
    return batch


SHARED = "share one cutoff date, and one already posted has another"
OCTOBER_END = date(2026, 10, 31)


def test_a_salary_account_opening_with_another_cutoff_than_the_pay_opening_is_refused(
    w: ImportWorld,
) -> None:
    """Pay first (cutoff 2 November), then the salary account's cash counted at 31 October:
    refused at validation and, approved before the pay opening posted, again under the locks.
    A till's opening is not affected."""
    early = _approved(
        w, "cash", [cash_row("SYN-C-E", w.salary.account.code, "900.00")],
        {"rows": 1, "amount_minor": 90000}, OCTOBER_END,
    )  # fmt: skip
    open_pay(w, w.employee)
    with pytest.raises(ClinicError) as posted:
        w.post(early)
    assert SHARED in posted.value.message
    assert w.salary.account.code not in posted.value.message
    assert not CashOpening.objects.filter(cash_account=w.salary).exists()
    late = w.stage("cash", [cash_row("SYN-C-L", w.salary.account.code, "900.00")],
                   cutoff=OCTOBER_END)  # fmt: skip
    assert w.validate(late) == {"rejected": 1}
    assert SHARED in " ".join(staging.rows_of(late, ["rejected"])[0].errors)
    w.run("cash", [cash_row("SYN-C-T", w.till.account.code, "50.00")],
          {"rows": 1, "amount_minor": 5000}, cutoff=OCTOBER_END)  # fmt: skip
    # The same cutoff posts.
    fund_salary(w)
    assert CashOpening.objects.filter(cash_account=w.salary).exists()


def test_a_pay_opening_with_another_cutoff_than_the_salary_account_opening_is_refused(
    w: ImportWorld,
) -> None:
    """The salary account's cash first (cutoff 2 November), then pay at 31 October: refused at
    validation and under the locks, and the refusal names no account (a pay preparer without
    cash.full learns nothing about which account pays salaries, D10-19, D10-24)."""
    early = _approved(
        w, "pay", [pay_row("SYN-P-E", w.employee.staff_code, "100.00")],
        {"rows": 1, "amount_minor": 10000}, OCTOBER_END,
    )  # fmt: skip
    fund_salary(w)
    with pytest.raises(ClinicError) as posted:
        w.post(early)
    assert SHARED in posted.value.message
    assert w.salary.account.code not in posted.value.message
    assert w.salary.account.name not in posted.value.message
    assert not PayOpening.objects.filter(employee=w.employee).exists()
    late = w.stage("pay", [pay_row("SYN-P-L", w.employee.staff_code, "100.00")],
                   cutoff=OCTOBER_END)  # fmt: skip
    assert w.validate(late) == {"rejected": 1}
    detail = " ".join(staging.rows_of(late, ["rejected"])[0].errors)
    assert SHARED in detail
    assert w.salary.account.code not in detail
    open_pay(w, w.employee)


def test_a_second_pay_opening_of_a_staff_record_with_a_later_cutoff_is_refused(
    w: ImportWorld,
) -> None:
    """GC-12: a second detailed opening of the same staff record with a later cutoff would move
    the guard for the first one's payments (a payment of the first made between the cutoffs
    could only be recorded with a false date). Pay openings share one cutoff."""
    w.run(
        "pay",
        [pay_row("SYN-P-1", w.employee.staff_code, "100.00", basis="detailed", item="SYN-IT-1")],
        {"rows": 1, "amount_minor": 10000},
    )
    first = PayOpening.objects.get(employee=w.employee)
    later = w.stage(
        "pay",
        [pay_row("SYN-P-2", w.employee.staff_code, "50.00", basis="detailed", item="SYN-IT-2")],
        cutoff=DAY_AFTER,
    )
    assert w.validate(later) == {"rejected": 1}
    assert SHARED in " ".join(staging.rows_of(later, ["rejected"])[0].errors)
    found = cutoffs.opening_cutoff("employee", w.employee.pk)
    assert found is not None and found.document_id == first.document_id
    # The same cutoff is accepted.
    w.run(
        "pay",
        [pay_row("SYN-P-3", w.employee.staff_code, "50.00", basis="detailed", item="SYN-IT-3")],
        {"rows": 1, "amount_minor": 5000},
    )


def test_opening_obligations_need_payroll_read_and_cash_full(w: ImportWorld) -> None:
    """GC-13: the amounts are restricted, as the opening's payment history is."""
    open_pay(w, w.employee)
    payroll_only = make_person(f"syn-pay-{random_tag()}", ["payroll.read"], w.at)
    cash_only = make_person(f"syn-cash-{random_tag()}", ["cash.full"], w.at)
    for who in (payroll_only, cash_only):
        with pytest.raises(ClinicError) as denied:
            payments.opening_obligations(w.authority(who), w.employee)
        assert denied.value.code is ErrorCode.FORBIDDEN
    assert [row.due for row in payments.opening_obligations(reader(w), w.employee)] == [10000]
