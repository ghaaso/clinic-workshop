"""S08 visibility rule for the operations History, document detail and reversal (D08-14).

S07 made a salary-paying cash account's ledger account restricted, so its documents are
restricted documents; the History rule for restricted documents (``audit.read`` and
``payroll.read``) then showed them, with the salary account's journal lines, to payroll holders
without ``cash.full``. The salary account's balance and history need ``cash.full`` (D07-12), so
this rule hides from anyone without it:

- every document with a journal line on a salary-paying account (payments, receipts, transfers,
  corrections of its cash, and pay payments);
- every S07 salary twin type (``<type>.salary``);
- the cash closes of a salary-paying account and their reviews, and the classifications of
  receipts into one (gate G08-16). These are finance-class documents without journal lines on
  the account, which S07 lists to ``audit.read`` with ``report.finance``; their existence and
  dates would show when the salary account was counted.

- the documents of S10's pay openings (D08-26): what an opening still has due needs
  ``cash.full`` (root gate GC-13), and the document's list of later postings would otherwise
  tell a ``payroll.read`` holder without it, by "1 later posting you cannot view", that the
  opening was paid; and their reversals, which would link to the hidden opening and mirror
  its amount (review of the follow-up, P2-1).

Pay accruals and corrections are not hidden (they need ``payroll.read`` only).
"""

from __future__ import annotations

from django.db.models import Q

from clinic.finance.models import (
    CashAccount,
    CashClose,
    CashCloseReview,
    CashCorrection,
    JournalLine,
    Obligation,
    ReceiptClassification,
)
from clinic.identity.permissions import Authority

CASH_FULL = "cash.full"


def salary_documents_hidden(authority: Authority) -> Q | None:
    if authority.has(CASH_FULL):
        return None
    salary_ledger = CashAccount.objects.filter(pays_salaries=True).values("account_id")
    moved = JournalLine.objects.filter(account_id__in=salary_ledger).values("journal__document_id")
    closes = CashClose.objects.filter(cash_account__pays_salaries=True).values("document_id")
    reviews = CashCloseReview.objects.filter(close__cash_account__pays_salaries=True).values(
        "document_id"
    )
    corrections = CashCorrection.objects.filter(cash_account__pays_salaries=True).values(
        "document_id"
    )
    classified = ReceiptClassification.objects.filter(
        receipt__cash_account__pays_salaries=True
    ).values("document_id")
    openings = Obligation.objects.filter(
        kind="opening", counterparty_kind="employee", restricted=True
    ).values("document_id")
    return (
        Q(pk__in=moved)
        | Q(doc_type__endswith=".salary")
        | Q(pk__in=closes)
        | Q(pk__in=reviews)
        | Q(pk__in=corrections)
        | Q(pk__in=classified)
        | Q(pk__in=openings)
        | Q(reversal_of_id__in=openings)
    )
