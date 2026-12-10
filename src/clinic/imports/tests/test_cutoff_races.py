"""Two-connection races for the opening cutoff guards (G10-20; D10-40), on the S02 harness.

Each race holds the first call's transaction open, runs the second on its own connection, and
reads from a third connection which row the second queued for (the S03 root-gate pattern,
G03-02). Every test names the lock it depends on:

1. A cash opening's post and a receipt dated on its cutoff, in both orders: the cash account's
   ``Account`` row (``cash.lock_accounts``, SELECT ... FOR UPDATE), taken by S10 before its
   first-record check and by S07 before its cutoff check.
2. A pay opening's post and the approval of an accrual for a period starting on its cutoff:
   the payroll payable ``Account`` row, taken by S10's pay opening and by S08's approval.
3. An opening pay obligation's payment and the opening's reversal: the opening document's row
   (the payment's FOR KEY SHARE against the reversal's FOR UPDATE).
4. A stock opening's post and a receipt verified for the same medicine: the medicine's
   catalogue item row (FOR UPDATE), which S10 holds once it registers the opening's batches
   (S01) and which S03's posting takes first, before the stock scopes. The scope rows
   (``inventory.ledger.lock_scopes``, taken by S10 for every counted location and by S03 before
   its cutoff check) are the second layer; the lock-removal record shows which one decides.

The lock-removal experiments are recorded in docs/tasks/opening-cutoff-guards/evidence/.
Timing (``second_was_blocked``) is evidence from this machine only; the outcome assertions do
not depend on it, except in the receipt race, which asserts the wait (RS-4): a call that waits
on a lock is always still running when the harness looks, so that assertion cannot fail by
chance. Serial (the check's single-process pass): each race holds a transaction open while a
second connection waits. Every name and figure is synthetic.
"""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from typing import Any

import pytest

from clinic.finance import cash
from clinic.finance.models import CashReceipt
from clinic.finance.testing import build_cash_world
from clinic.identity.testing import Clock
from clinic.imports.models import CashOpening, PayOpening, StagedBatch, StockOpening
from clinic.imports.testing import (
    CUTOFF,
    ImportWorld,
    build_import_world,
    cash_row,
    make_person,
    pay_row,
    stock_row,
)
from clinic.inventory.models import StockMovement
from clinic.operations.reversal import reverse_document
from clinic.operations.testing import context_for, lcu, race_and_see, random_tag
from clinic.people import accruals, payments, staff
from clinic.people.models import PayAccrual, PayPayment
from clinic.purchasing import orders
from clinic.purchasing import posting as receipt_posting
from clinic.purchasing.testing import LineSpec, saved_check
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.serial

ACCOUNT = "clinic_finance_account"
DOCUMENT = "clinic_operations_posteddocument"
ITEM = "clinic_catalogue_item"


@pytest.fixture
def committed_imports(committed_db: None, frozen_clock: Clock) -> ImportWorld:
    return build_import_world(frozen_clock.now())


def _code(error: BaseException | None) -> ErrorCode | None:
    return error.code if isinstance(error, ClinicError) else None


def _approved(w: ImportWorld, target: str, rows: list[dict[str, str]], control: Any) -> Any:
    batch = w.stage(target, rows)
    w.validate(batch)
    w.submit(batch)
    w.approve(batch, control)
    batch.refresh_from_db()
    return batch


def _cash_batch(w: ImportWorld, account: Any, minor: int) -> StagedBatch:
    rows = [cash_row(f"SYN-C-{random_tag()}", account.account.code, f"{minor / 100:.2f}")]
    batch: StagedBatch = _approved(w, "cash", rows, {"rows": 1, "amount_minor": minor})
    return batch


def _receipt_on_cutoff(w: ImportWorld) -> Any:
    cashier = make_person(f"syn-cashier-{random_tag()}", ["money.receive"], w.at)
    return lambda: cash.receive_cash(
        context_for(cashier, w.at), key=uuid.uuid4(), cash_account_id=w.till.pk,
        amount=lcu(1000), received_date=CUTOFF, posting_date=CUTOFF,
    )  # fmt: skip


def test_a_receipt_on_the_cutoff_racing_the_cash_opening(committed_imports: ImportWorld) -> None:
    """Lock: the till's Account row. The opening holds it; the receipt queues on it and then
    reads the committed opening and refuses."""
    w = committed_imports
    build_cash_world(w.at)
    batch = _cash_batch(w, w.till, 50000)
    seen = race_and_see(lambda: w.post(batch), _receipt_on_cutoff(w))
    assert seen.race.first.error is None
    assert _code(seen.race.second.error) is ErrorCode.INVALID_VALUE, seen.race.second.error
    assert "already contains everything up to its cutoff" in str(seen.race.second.error)
    if seen.race.second_was_blocked:
        assert seen.waited_for_update_of(ACCOUNT), seen.waits
    assert CashOpening.objects.filter(cash_account=w.till).count() == 1
    assert not CashReceipt.objects.filter(cash_account=w.till).exists()


def test_the_cash_opening_racing_a_receipt_on_its_cutoff(committed_imports: ImportWorld) -> None:
    """The other order, same lock: the receipt holds the account; the opening queues on it and
    then finds the receipt (an opening is the account's first record, D10-13)."""
    w = committed_imports
    build_cash_world(w.at)
    batch = _cash_batch(w, w.till, 50000)
    seen = race_and_see(_receipt_on_cutoff(w), lambda: w.post(batch))
    assert seen.race.first.error is None
    assert _code(seen.race.second.error) is ErrorCode.INVALID_VALUE, seen.race.second.error
    if seen.race.second_was_blocked:
        assert seen.waits, "the opening waited on a lock"
    assert not CashOpening.objects.filter(cash_account=w.till).exists()
    assert CashReceipt.objects.filter(cash_account=w.till).count() == 1


def test_an_accrual_approval_racing_the_pay_opening(committed_imports: ImportWorld) -> None:
    """Lock: the payroll payable Account row. The drafted accrual's approval queues behind the
    pay opening's post, then reads the opening and refuses; an opening and an accrual for the
    same period never both stand."""
    w = committed_imports
    maker = w.authority(w.preparer)
    period = staff.add_period(maker, employee_id=w.employee.pk, start=CUTOFF, end=CUTOFF)
    draft = accruals.start_accrual(
        maker, period_id=period.pk, base=lcu(30000), source_reference="SYN-SHEET-RACE"
    )
    draft.refresh_from_db()
    rows = [pay_row("SYN-P-RACE", w.employee.staff_code, "100.00")]
    batch = _approved(w, "pay", rows, {"rows": 1, "amount_minor": 10000})

    def approve() -> Any:
        return accruals.approve(
            w.ctx(), key=uuid.uuid4(), accrual_id=draft.pk, version=draft.version
        )

    seen = race_and_see(lambda: w.post(batch), approve)
    assert seen.race.first.error is None
    assert _code(seen.race.second.error) is ErrorCode.INVALID_VALUE, seen.race.second.error
    if seen.race.second_was_blocked:
        assert seen.waited_for_update_of(ACCOUNT), seen.waits
    assert PayOpening.objects.filter(employee=w.employee).count() == 1
    assert not PayAccrual.objects.filter(employee=w.employee, status="posted").exists()


def test_paying_an_opening_obligation_racing_its_reversal(committed_imports: ImportWorld) -> None:
    """Lock: the opening document's row. The reversal holds it FOR UPDATE; the payment's FOR
    KEY SHARE queues, then reads the reversed opening and refuses; nothing is paid."""
    w = committed_imports
    w.post(_cash_batch(w, w.salary, 90000))
    rows = [pay_row("SYN-P-REV", w.employee.staff_code, "100.00")]
    w.post(_approved(w, "pay", rows, {"rows": 1, "amount_minor": 10000}))
    opening = PayOpening.objects.get(employee=w.employee)
    payer = make_person(
        f"syn-payer-{random_tag()}", ["payroll.read", "payroll.pay", "cash.full"], w.at
    )

    def reverse() -> Any:
        return reverse_document(
            w.ctx(w.second_reviewer), key=uuid.uuid4(), document_id=opening.document_id,
            reason="SYN wrong file",
        )  # fmt: skip

    def pay() -> Any:
        return payments.record_payment(
            w.ctx(payer), key=uuid.uuid4(), employee_id=w.employee.pk,
            cash_account_id=w.salary.pk, allocations=[],
            openings=[(opening.obligation_id, lcu(4000))],
        )  # fmt: skip

    seen = race_and_see(reverse, pay)
    assert seen.race.first.error is None
    assert _code(seen.race.second.error) is ErrorCode.INVALID_VALUE, seen.race.second.error
    if seen.race.second_was_blocked:
        assert seen.waited_for_update_of(DOCUMENT) or any(
            wait.table == DOCUMENT for wait in seen.waits
        ), seen.waits
    assert not PayPayment.objects.filter(employee=w.employee).exists()


def test_a_receipt_racing_the_stock_opening(committed_imports: ImportWorld) -> None:
    """Lock: the medicine's item row (and behind it its stock scopes). The opening holds both;
    the receipt (checked in before the opening) queues on the item row, then reads the opening
    and refuses. One opening, no receipt movement."""
    w = committed_imports
    receiver = make_person(
        f"syn-receiver-{random_tag()}", ["receipt.create", "supplier.read"],
        w.at - timedelta(hours=1),
    )  # fmt: skip
    doctor = make_person(
        f"syn-doctor-{random_tag()}",
        ["receipt.verify", "supplier.read", "stock.read"],
        w.at,
    )
    supplier = orders.create_supplier(w.authority(w.setup), name="SYN Supplier R")
    spec = LineSpec(pack=None, offered="4", accepted="4", rejected="0", lot="SYN-LOT-R",
                    expiry=date(2027, 6, 30))  # fmt: skip
    check = saved_check(
        w.authority(receiver, w.at - timedelta(minutes=30)), supplier, [(w.amoxil_500, spec)],
        reference="SYN-DN-R", delivery_date=CUTOFF,
    )  # fmt: skip
    check.refresh_from_db()
    control = {
        "rows": 1, "value_minor": 1000, "unknown_cost_rows": 0,
        "quantities": {w.amoxil_500.sku: "10"},
    }  # fmt: skip
    batch = _approved(
        w, "stock", [stock_row("SYN-S-R", "10", code=w.amoxil_500.sku, cost="1.00")], control
    )

    def verify() -> Any:
        return receipt_posting.verify_and_post(
            context_for(doctor, w.at), key=uuid.uuid4(), check_id=check.pk, version=check.version
        )

    seen = race_and_see(lambda: w.post(batch), verify)
    assert seen.race.first.error is None
    assert _code(seen.race.second.error) is ErrorCode.INVALID_VALUE, seen.race.second.error
    # The receipt waits on the item row and then reads the standing opening. A receipt that
    # took no lock would read the waiting batch instead and meet the hold, so only the
    # opening's refusal is accepted and the wait is asserted (RS-4).
    assert str(seen.race.second.error).startswith("INVALID_VALUE: This medicine's opening stock"), (
        seen.race.second.error
    )
    assert seen.race.second_was_blocked
    # Changed expectation (kernel follow-up, G04-18, D02-38): the receipt locks its items
    # FOR NO KEY UPDATE, whose tuple lock is ExclusiveLock (FOR UPDATE's is AccessExclusiveLock,
    # which `waited_for_update_of` pins). Same row, same order, same refusal.
    assert [
        (w_.statement.startswith(f'SELECT "{ITEM}".'), w_.table, w_.mode) for w_ in seen.waits
    ] == [(True, ITEM, "ExclusiveLock")], seen.waits
    assert StockOpening.objects.filter(item=w.amoxil_500).count() == 1
    assert not StockMovement.objects.filter(
        item=w.amoxil_500, document__doc_type="receipt"
    ).exists()


def test_a_count_started_while_the_submission_commits_is_not_saved(
    committed_imports: ImportWorld,
) -> None:
    """Lock: none (root gate round 3, GE-01). The submission's first-record check (RS-5) and
    the hold are read without a lock, so a count started while the submission is still open
    is seen by neither: both commit. The count's save is then held, which is what the save's
    pending check is for; cancelling the count lets the import post its opening."""
    from clinic.reconciliation import counts
    from clinic.reconciliation.models import Count

    w = committed_imports
    batch = w.stage("stock", [stock_row("SYN-S-H", "10", code=w.amoxil_500.sku, cost="1.00")])
    w.validate(batch)
    counter = make_person(
        f"syn-counter-{random_tag()}", ["catalogue.read", "stock.read", "count.capture"],
        w.at - timedelta(hours=1),
    )  # fmt: skip

    def start() -> Any:
        return counts.start(w.authority(counter, w.at), item=w.amoxil_500, key=uuid.uuid4())

    seen = race_and_see(lambda: w.submit(batch), start)
    assert seen.race.first.error is None, seen.race.first.error
    assert seen.race.second.error is None, seen.race.second.error
    count = Count.objects.get(item=w.amoxil_500)
    with pytest.raises(ClinicError) as saved:
        counts.save(
            context_for(counter, w.at), key=uuid.uuid4(), count_id=count.pk, version=count.version
        )
    assert saved.value.message.startswith("This medicine is in a stock import")
    counts.cancel(w.authority(counter, w.at), count.pk, count.version, reason="SYN raced")
    batch.refresh_from_db()
    w.approve(
        batch,
        {"rows": 1, "value_minor": 1000, "unknown_cost_rows": 0,
         "quantities": {w.amoxil_500.sku: "10"}},
    )  # fmt: skip
    batch.refresh_from_db()
    w.post(batch)
    assert StockOpening.objects.filter(item=w.amoxil_500).count() == 1
