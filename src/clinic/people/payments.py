"""S08 pay payments: money paid to one employee, allocated to their approved accruals (T11).

A payment is recorded through S07's :func:`clinic.finance.cash.pay_out` inside this module's own
command and under its own restricted document type (D07-12): the cash account is locked with
``cash.lock_accounts`` and checked with ``cash.require_cash(..., on=posting_date)`` (inside
``pay_out``), and a salary-paying account needs ``cash.full`` and a restricted document.

Pay is paid only from a cash account marked as paying salaries (D08-11): an ordinary till's
history is open to every holder of the finance permissions, so a wage paid from it could be read
off its balance. Whether the clinic keeps such an account, and who holds ``cash.full``, is an
owner question (Q-08, Q-03); the flag must reflect real custody, not hide names.

A payment settles payroll payable and never touches payroll expense: the accrual already
recognized it. It is allocated only to standing accruals of the same employee, at most what each
still has due; there is no pay advance and no unallocated remainder (D08-13), so a payment never
creates an employee debt. Paid, partial and unpaid are calculated from the allocations.

It may also settle the employee's standing opening obligations (S10's opening unpaid pay; wave
board G10-20, D08-25): ``opening_obligations`` lists them, and the same command allocates to
them in full, at most what each still has due, recorded as ``PayOpeningLine`` rows. The opening
already holds that pay as payable, so paying it books no payroll expense either. A payment, an
accrual or a correction dated on or before a standing pay opening's cutoff is refused: the
opening already contains it (``operations.cutoffs``).

Locks, in the S02 global order: each accrual's chain lock (its original row, sorted), then the
version documents and the opening obligations' documents (FOR KEY SHARE), then the document,
then the cash and payroll payable accounts (the lock S10's pay opening is posted under, so the
cutoff is read after it), then the settlement and obligations.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any, Final

from django.db import connection
from django.db.models import QuerySet

from clinic.finance import cash, ledger
from clinic.finance.models import CashAccount, Obligation
from clinic.identity.permissions import Authority
from clinic.operations import cutoffs
from clinic.operations.kernel import (
    CommandContext,
    DocumentType,
    Outcome,
    Posting,
    register_document_type,
    run_command,
)
from clinic.operations.models import PostedDocument
from clinic.people import access
from clinic.people.accruals import (
    EMPLOYEE,
    _money,
    _not_own,
    figures,
    is_reversed,
    lock_version_documents,
    payroll_account,
    standing_versions,
)
from clinic.people.models import (
    Employee,
    PayAccrual,
    PayOpeningLine,
    PayPayment,
    PayPaymentLine,
)
from clinic.people.staff import clean, invalid
from clinic.shared.errors import ClinicError, ErrorCode
from clinic.shared.money import Money

PAY_PAYMENT: Final = register_document_type(
    DocumentType("people.pay_payment", "PPY", "restricted", "payroll.pay", label="Pay payment")
)
OPERATION: Final = "people.pay_payment.record"


def salary_accounts() -> QuerySet[CashAccount]:
    return CashAccount.objects.select_related("account").filter(
        pays_salaries=True, account__is_active=True
    )


def _salary_account(cash_account_id: uuid.UUID | str) -> CashAccount:
    found = salary_accounts().filter(pk=cash_account_id).first()
    if found is None:
        raise invalid("Pay is paid only from one of the listed salary accounts.", "cash_account")
    return found


def _exceeds_due(what: str = "accrual") -> ClinicError:
    # No amounts in the message: the contract keeps salary values out of error bodies.
    return ClinicError(
        ErrorCode.ALLOCATION_EXCEEDS_DUE,
        f"This is more than the {what} still has due; nothing was posted.",
        field_errors={"amount": ["More than the amount due."]},
        suggested_next_action=f"Refresh the {what} and pay at most what is due.",
    )


@dataclass(frozen=True, slots=True)
class OpeningObligation:
    """A standing opening obligation of one employee (S10's opening unpaid pay) and what it
    still has due, in minor units (restricted, like every pay figure)."""

    obligation: Obligation
    document: PostedDocument
    due: int


def _standing_openings() -> QuerySet[Obligation]:
    return Obligation.objects.filter(
        kind="opening",
        counterparty_kind=EMPLOYEE,
        restricted=True,
        document__reversed_by__isnull=True,
    )


def _opening_rows(employee_id: uuid.UUID | str) -> QuerySet[Obligation]:
    return _standing_openings().filter(counterparty_id=employee_id)


def _with_due(rows: QuerySet[Obligation]) -> list[OpeningObligation]:
    return [
        OpeningObligation(row, row.document, row.amount_minor - ledger.allocated_to(row))
        for row in rows.select_related("document").order_by("document__number")
    ]


def opening_obligations(authority: Authority, employee: Employee) -> list[OpeningObligation]:
    """The employee's standing opening obligations, oldest document first, with what each still
    has due (fully paid ones included, at zero): restricted amounts, so ``payroll.read`` and
    ``cash.full`` like the payments (D08-14; root gate GC-13)."""
    access.require(authority, "cash.full")
    return _with_due(_opening_rows(employee.pk))


def outstanding_openings(authority: Authority) -> list[OpeningObligation]:
    """Every standing opening obligation that still has something due, oldest document first,
    for the payment page (D08-26): ``payroll.read`` and ``cash.full``, as
    :func:`opening_obligations`. The caller leaves out the person's own pay record."""
    access.require(authority, "cash.full")
    return [found for found in _with_due(_standing_openings()) if found.due > 0]


def _lock_documents(ids: list[str]) -> None:
    """The opening obligations' documents FOR KEY SHARE in id order, as the accruals' version
    documents (D08-19): a reversal of the opening in flight holds its document FOR UPDATE, so
    the payment waits for it here, before any account, and then reads it."""
    if ids:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT id FROM clinic_operations_posteddocument WHERE id = ANY(%s::uuid[]) "
                "ORDER BY id FOR KEY SHARE",
                [sorted(ids)],
            )


def _parts(
    entries: Sequence[tuple[uuid.UUID | str, Money]], what: str
) -> list[tuple[uuid.UUID, int]]:
    parts: list[tuple[uuid.UUID, int]] = []
    for ident, amount in entries:
        if not isinstance(amount, Money):
            raise invalid("Enter an amount.", "amount")
        minor = ledger.require_ledger_money(amount, ledger.ledger_currency())
        if minor <= 0:
            raise invalid("Enter an amount above zero.", "amount")
        parts.append((uuid.UUID(str(ident)), minor))
    if len({ident for ident, _ in parts}) != len(parts):
        raise invalid(f"Each {what} appears once in a payment.", what)
    return parts


def _spread(original: PayAccrual, minor: int) -> list[tuple[Obligation, Money]]:
    """``minor`` over the chain's obligations, oldest first, each up to its unpaid part."""
    ids = [v.obligation_id for v in standing_versions(original) if v.obligation_id is not None]
    by_id = {o.pk: o for o in Obligation.objects.filter(pk__in=ids)}
    parts: list[tuple[Obligation, Money]] = []
    left = minor
    for ident in ids:
        obligation = by_id[ident]
        free = obligation.amount_minor - ledger.allocated_to(obligation)
        take = min(left, free)
        if take > 0:
            parts.append((obligation, _money(take)))
            left -= take
    if left:
        raise _exceeds_due()
    return parts


def record_payment(
    ctx: CommandContext,
    *,
    key: object,
    employee_id: uuid.UUID | str,
    cash_account_id: uuid.UUID | str,
    allocations: Sequence[tuple[uuid.UUID | str, Money]],
    paid_date: date | None = None,
    posting_date: date | None = None,
    reference: str = "",
    openings: Sequence[tuple[uuid.UUID | str, Money]] = (),
) -> Outcome:
    """Record money paid to one employee from a salary-paying account (UI-58 R2), allocated to
    their accruals and, through ``openings`` (obligation id and amount, from
    :func:`opening_obligations`), to their opening unpaid pay. Not a bank instruction: it
    records a payment that was made.

    Every pay account pays salaries (D08-11), so the capabilities are fixed: nothing about an
    account or an accrual is looked up before the kernel has checked them."""
    if not allocations and not openings:
        raise invalid("Choose the accrual this payment settles.", "accrual")
    parts = _parts(allocations, "accrual")
    opening_parts = _parts(openings, "opening")
    total = sum(minor for _, minor in parts) + sum(minor for _, minor in opening_parts)
    paid = paid_date or ctx.business_date
    if paid > ctx.business_date:
        raise invalid("The payment date cannot be in the future.", "paid_date")
    note = clean(reference, 64, "reference")
    payload = {
        "employee": uuid.UUID(str(employee_id)),
        "cash_account": uuid.UUID(str(cash_account_id)),
        "allocations": sorted((str(ident), _money(minor)) for ident, minor in parts),
        "paid_date": paid_date,
        "posting_date": posting_date,
        "reference": note,
    }
    if opening_parts:
        # Only when given, so a payment recorded before this change replays under its key.
        payload["openings"] = sorted((str(ident), _money(minor)) for ident, minor in opening_parts)

    def body(posting: Posting) -> Mapping[str, Any]:
        account = _salary_account(cash_account_id)
        employee = Employee.objects.filter(pk=employee_id).first()
        if employee is None:
            raise access.not_found()
        _not_own(ctx.authority, employee, "pay")
        ids = sorted(str(ident) for ident, _ in parts)
        roots = {
            str(row.pk): row
            for row in PayAccrual.objects.select_for_update(no_key=True)
            .filter(pk__in=ids, corrects__isnull=True)
            .order_by("id")
        }
        # The accruals' version documents FOR KEY SHARE before reading what is due or locking an
        # account: waits for a reversal in flight in its own order (gate G08-06).
        lock_version_documents(list(roots.values()))
        named = [str(ident) for ident, _ in opening_parts]
        documents = Obligation.objects.filter(pk__in=named).values_list("document_id", flat=True)
        _lock_documents([str(ident) for ident in documents])
        # Read after the document lock: a reversal of an opening that committed meanwhile shows.
        standing_openings = {
            str(row.pk): row
            for row in _opening_rows(employee.pk).filter(pk__in=named).select_related("document")
        }
        record_id = uuid.uuid4()
        targets: list[tuple[Obligation, Money]] = []
        opening_dates: list[date] = []
        for ident, minor in opening_parts:
            row = standing_openings.get(str(ident))
            if row is None:
                raise invalid("Choose one of this person's listed opening balances.", "opening")
            if minor > row.amount_minor - ledger.allocated_to(row):
                raise _exceeds_due("opening balance")
            targets.append((row, _money(minor)))
            opening_dates.append(row.document.posting_date)
        for ident, minor in parts:
            original = roots.get(str(ident))
            if original is None or original.employee_id != employee.pk:
                raise invalid("Choose one of this person's listed accruals.", "accrual")
            if original.status != "posted" or not standing_versions(original):
                raise invalid("That accrual is not approved, or it was reversed.", "accrual")
            if minor > figures(original).due:
                raise _exceeds_due()
            targets.extend(_spread(original, minor))
        document = posting.open_document(
            PAY_PAYMENT,
            source_kind=PAY_PAYMENT.code,
            source_id=record_id,
            source_date=paid,
            posting_date=posting_date,
            reason=f"Pay payment {employee.staff_code}",
        )
        # No advance (D08-13, gate G08-09): a payment is posted on or after the posting date of
        # every standing version of the accruals it pays.
        latest_posted = max(
            [
                *(
                    v.posted_document.posting_date
                    for original in roots.values()
                    for v in standing_versions(original)
                    if v.posted_document is not None
                ),
                *opening_dates,
            ]
        )
        if document.posting_date < latest_posted:
            raise invalid(
                "A pay payment is posted on or after the approval it pays.", "posting_date"
            )
        payable = payroll_account("payroll_payable")
        cash.lock_accounts([account.account, payable])
        # Under the payroll payable lock, which S10's pay opening is posted under (G10-20).
        cutoffs.refuse_on_or_before(
            "employee", employee.pk, [document.posting_date, paid], field="paid_date"
        )
        try:
            payment = cash.pay_out(
                posting,
                document,
                cash=account,
                purpose="pay",
                counterparty_kind=EMPLOYEE,
                counterparty_id=employee.pk,
                amount=_money(total),
                payable=payable,
                allocations=targets,
                paid_date=paid,
                reference=note,
            )
        except ClinicError as error:
            if error.code is ErrorCode.ALLOCATION_EXCEEDS_DUE:
                what = "accrual or opening balance" if parts and opening_parts else "accrual"
                raise _exceeds_due("opening balance" if not parts else what) from None
            raise
        record = PayPayment.objects.create(
            id=record_id, document=document, employee=employee, payment=payment, amount_minor=total
        )
        PayPaymentLine.objects.bulk_create(
            [
                PayPaymentLine(pay_payment=record, accrual_id=ident, amount_minor=minor)
                for ident, minor in parts
            ]
        )
        PayOpeningLine.objects.bulk_create(
            [
                PayOpeningLine(pay_payment=record, obligation_id=ident, amount_minor=minor)
                for ident, minor in opening_parts
            ]
        )
        posting.checkpoint("after_pay_payment")
        return {"payment": document.number}

    return run_command(
        ctx,
        operation=OPERATION,
        key=key,
        payload=payload,
        capabilities=(access.PAY, access.READ, "cash.full"),
        classification="restricted",
        body=body,
        restricted=True,
    )


def opening_payment_history(authority: Authority, obligation: Obligation) -> list[PayOpeningLine]:
    """The payments of one opening obligation (``payroll.read`` and ``cash.full``, as D08-14)."""
    access.require(authority, "cash.full")
    return list(
        PayOpeningLine.objects.filter(obligation=obligation)
        .select_related("pay_payment__document")
        .order_by("pay_payment__document__posted_at", "pay_payment__document__number", "id")
    )


def recent_opening_lines(authority: Authority, limit: int = 20) -> list[PayOpeningLine]:
    """The latest opening-balance payment lines, for UI-58 R4 beside :func:`recent_lines`
    (``payroll.read`` and ``cash.full``, D08-14, D08-26)."""
    access.require(authority, "cash.full")
    return list(
        PayOpeningLine.objects.select_related(
            "pay_payment__document", "pay_payment__employee"
        ).order_by("-pay_payment__document__posted_at", "-pay_payment__document__number", "id")[
            :limit
        ]
    )


def payment_history(authority: Authority, original: PayAccrual) -> list[PayPaymentLine]:
    """The payments of one accrual. Single payments are movements of the salary account, so
    they need ``cash.full`` as well as ``payroll.read`` (D08-14, gate G08-08)."""
    access.require(authority, "cash.full")
    return list(
        PayPaymentLine.objects.filter(accrual=original)
        .select_related("pay_payment__document", "pay_payment__payment__cash_account__account")
        .order_by("pay_payment__document__posted_at", "pay_payment__document__number", "id")
    )


def is_reversed_line(line: PayPaymentLine | PayOpeningLine) -> bool:
    """Whether the payment that carries ``line`` was reversed (its allocation released)."""
    return is_reversed(line.pay_payment.document_id)


def recent_lines(authority: Authority, limit: int = 20) -> list[PayPaymentLine]:
    """The latest pay payment lines, for UI-58 R4 (``payroll.read`` and ``cash.full``, D08-14)."""
    access.require(authority, "cash.full")
    return list(
        PayPaymentLine.objects.select_related(
            "pay_payment__document", "pay_payment__employee", "pay_payment__payment"
        ).order_by("-pay_payment__document__posted_at", "-pay_payment__document__number", "id")[
            :limit
        ]
    )
