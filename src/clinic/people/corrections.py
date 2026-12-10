"""S08 corrections: a later version of a posted accrual posts only its difference (T11).

A correction states the accrual's new full net (base and components) and a reason; its approval
compares that net with the net of the version it replaces, under the accrual's chain lock (the
original row, ``FOR NO KEY UPDATE``, also taken by every pay payment against the accrual):

- an increase recognizes the difference as one more restricted obligation and posts payroll
  expense against payroll payable for it;
- a reduction posts payroll payable against payroll expense and records the difference as a
  ``pay_reduction`` settlement allocated to the chain's obligations, newest first (D08-09). It
  is refused when the new net would be below what was already paid: an overpayment is never
  turned into an employee debt or a deduction from later pay automatically (data model,
  "States"); recovering one needs a case type the clinic has not defined (Q-09, D08-12).

Each version depends on the version it replaces, so an earlier version cannot be reversed
while a later one stands, and a correction is approved only against the version it was
prepared from (VERSION_CONFLICT otherwise). Expense never doubles: the chain's expense is the
sum of its standing versions' differences, which is the latest net.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import date
from typing import Any

from clinic.finance import cash, ledger
from clinic.finance.ledger import Entry
from clinic.finance.models import Obligation
from clinic.operations.kernel import Posting
from clinic.people.accruals import (
    EMPLOYEE,
    PAY_CORRECTION,
    _money,
    lock_version_documents,
    mark_approved,
    open_version_document,
    payroll_account,
    refuse_before_pay_opening,
    standing_versions,
)
from clinic.people.models import Employee, PayAccrual
from clinic.people.staff import invalid
from clinic.shared.errors import ClinicError, ErrorCode

CORRECTS = "corrects"


def lock_chain(original_id: uuid.UUID | str | None) -> PayAccrual:
    """The original accrual row locked ``FOR NO KEY UPDATE``: the chain lock that orders
    corrections and payments of one accrual (the row itself never changes once posted)."""
    if original_id is None:
        raise invalid("Choose one of the listed accruals.", "accrual")
    found = PayAccrual.objects.select_for_update(no_key=True).filter(pk=original_id).first()
    if found is None or found.corrects_id is not None:
        raise invalid("Choose one of the listed accruals.", "accrual")
    return found


def post_correction(
    posting: Posting,
    draft: PayAccrual,
    employee: Employee,
    net: int,
    posting_date: date | None,
) -> Mapping[str, Any]:
    original = lock_chain(draft.corrects_id)
    # Every version's document FOR KEY SHARE, before reading what stands (gate G08-05): a
    # reversal of the replaced version in flight is waited for, then read, and the correction
    # refuses with VERSION_CONFLICT below; migration 0008 checks the same in the database.
    lock_version_documents([original])
    standing = standing_versions(original)
    if not standing:
        raise invalid("The accrual this corrects was reversed; nothing to correct.")
    latest = standing[-1]
    if draft.previous_id != latest.pk:
        raise ClinicError(
            ErrorCode.VERSION_CONFLICT,
            "The accrual changed after this correction was prepared.",
            suggested_next_action="Abandon this draft and prepare the correction again.",
        )
    current = latest.net_minor or 0
    delta = net - current
    if delta == 0:
        raise invalid("The corrected net equals the current one; there is nothing to post.")
    document = open_version_document(posting, draft, employee, PAY_CORRECTION, posting_date)
    if latest.posted_document is not None:
        # A correction never changes an earlier day's payroll (gate G08-09).
        if document.posting_date < latest.posted_document.posting_date:
            raise invalid(
                "A correction is posted on or after the version it replaces.", "posting_date"
            )
        posting.depends_on(document, latest.posted_document, CORRECTS)
    expense, payable = payroll_account("payroll_expense"), payroll_account("payroll_payable")
    cash.lock_accounts([expense, payable])
    # Defence in depth, unreachable today (root gate GC-10): a standing accrual's period starts
    # after any standing pay opening's cutoff (S10 and the approval refuse otherwise), an
    # accrual is posted once its period has started, and a correction on or after the version
    # it replaces, so nothing this guard compares can be on or before the cutoff.
    refuse_before_pay_opening(draft, employee, document)
    if delta > 0:
        amount = _money(delta)
        obligation = ledger.recognize_obligation(
            posting,
            document,
            kind="pay_accrual",
            counterparty_kind=EMPLOYEE,
            counterparty_id=employee.pk,
            amount=amount,
            due_date=original.due_date,
            restricted=True,
        )
        ledger.post_journal(
            posting,
            document,
            purpose="pay_correction",
            entries=[
                Entry(expense, debit=amount),
                Entry(
                    payable,
                    credit=amount,
                    obligation=obligation,
                    counterparty_kind=EMPLOYEE,
                    counterparty_id=employee.pk,
                ),
            ],
        )
        mark_approved(posting, draft, document, net=net, delta=delta, obligation=obligation)
        return {"correction": document.number}
    reduction = -delta
    obligation_ids = sorted(str(v.obligation_id) for v in standing if v.obligation_id is not None)
    locked = list(
        Obligation.objects.select_for_update().filter(pk__in=obligation_ids).order_by("id")
    )
    unpaid = {str(o.pk): o.amount_minor - ledger.allocated_to(o) for o in locked}
    if reduction > sum(unpaid.values()):
        raise invalid(
            "A reduction cannot take the accrual below what was already paid. An overpayment is "
            "not recovered from later pay automatically.",
            "base",
            "Check the payments first; recovering an overpayment needs a decision by the clinic.",
        )
    amount = _money(reduction)
    ledger.post_journal(
        posting,
        document,
        purpose="pay_correction",
        entries=[
            Entry(payable, debit=amount, counterparty_kind=EMPLOYEE, counterparty_id=employee.pk),
            Entry(expense, credit=amount),
        ],
    )
    settlement = ledger.open_settlement(
        posting,
        document,
        kind="pay_reduction",
        counterparty_kind=EMPLOYEE,
        counterparty_id=employee.pk,
        amount=amount,
        restricted=True,
    )
    targets: list[tuple[Obligation, Any]] = []
    left = reduction
    by_id = {str(o.pk): o for o in locked}
    newest_first = [str(v.obligation_id) for v in reversed(standing) if v.obligation_id]
    for ident in newest_first:
        take = min(left, unpaid[ident])
        if take > 0:
            targets.append((by_id[ident], _money(take)))
            left -= take
        if left == 0:
            break
    ledger.allocate(posting, document, settlement, targets)
    mark_approved(posting, draft, document, net=net, delta=delta, reduction=settlement)
    return {"correction": document.number}
