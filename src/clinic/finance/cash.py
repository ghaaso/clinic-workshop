"""S07 commands: expenses, cash receipts, internal transfers, cash closes and corrections.

Implementation plan S07; data model "Monetary engine"; S07 decision record (D07-xx). Every
command runs through :func:`clinic.operations.kernel.run_command` (capability check, idempotency
key, audit, one transaction, deferred checks before commit) and writes money only through
:mod:`clinic.finance.ledger`; the typed rows here say what a posted journal was for and never
replace it. Journals:

==============================  ===============================  ===============================
Command                         Debit                            Credit
==============================  ===============================  ===============================
Expense accrual                 category's operating expense     expense payable (obligation)
Payment (expense, S06, S08)     payable (allocated)              cash account
Cash receipt, sales reference   cash account                     sales-receipt control
Cash receipt, unclassified      cash account                     unclassified-receipt control
Classification                  unclassified-receipt control     sales-receipt control
Internal transfer               target cash account              source cash account
Correction raising cash         cash account                     correction control
Correction lowering cash        correction control               cash account
==============================  ===============================  ===============================

A cash close posts no journal: it records the expected amount (the account's whole posted
journal as it stands when the close is recorded, read under the account's lock) beside the
counted amount (entered, never derived), and the variance is only shown. Its cutoff is on or
after every posting date already on the account and after the previous close's cutoff, so that
journal is the journal through the cutoff (gate round 2, W1 and W2). Nothing here touches stock.

Locks, in the S02 global order (D02-08): a row being reviewed, classified or corrected first;
then every document the command opens (period row and number counter) before any account, so a
command that opens two documents cannot hold an account while waiting for a counter; then the
command's accounts in one sorted batch; then settlements and obligations (the ledger). A cash
account's recorded balance is checked under its lock, so two payments from one till cannot both
spend the same money (D07-04); a deferred database check repeats it at commit.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any, Final

from django.db import connection, transaction
from django.db.models import QuerySet, Sum
from django.db.models.functions import Length

from clinic.finance import ledger
from clinic.finance.ledger import Entry
from clinic.finance.models import (
    CASH_KINDS,
    Account,
    CashAccount,
    CashClose,
    CashCloseReview,
    CashCorrection,
    CashReceipt,
    CashTransfer,
    Expense,
    ExpenseCategory,
    JournalLine,
    Obligation,
    Payee,
    Payment,
    ReceiptClassification,
)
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
from clinic.operations.models import AuditEvent, PostedDocument
from clinic.shared.errors import ClinicError, ErrorCode
from clinic.shared.money import Money

EXPENSE: Final = register_document_type(
    DocumentType("finance.expense", "EXP", "finance", "expense.post", label="Expense")
)
PAYMENT: Final = register_document_type(
    DocumentType("finance.payment", "PAY", "finance", "money.pay", label="Payment")
)
CASH_RECEIPT: Final = register_document_type(
    DocumentType("finance.cash_receipt", "CSR", "finance", "money.receive", label="Cash receipt")
)
CLASSIFICATION: Final = register_document_type(
    DocumentType(
        "finance.receipt_classification",
        "CRC",
        "finance",
        "money.receive",
        label="Receipt classification",
    )
)
# Posting a transfer needs money.pay and money.receive (the UI track's interim guard for the
# PROPOSED transfer.internal); reversing one needs the stricter cash.close (D07-10).
TRANSFER: Final = register_document_type(
    DocumentType("finance.cash_transfer", "TRF", "finance", "cash.close", label="Internal transfer")
)
CASH_CLOSE: Final = register_document_type(
    DocumentType("finance.cash_close", "CCL", "finance", None, label="Cash close")
)
CLOSE_REVIEW: Final = register_document_type(
    DocumentType("finance.cash_close_review", "CCV", "finance", None, label="Cash close review")
)
CORRECTION: Final = register_document_type(
    DocumentType("finance.cash_correction", "CCO", "finance", "cash.close", label="Cash correction")
)


def _salary_twin(base: DocumentType, prefix: str) -> DocumentType:
    """The restricted twin of a type that moves cash (G07-03): a salary-paying cash account's
    ledger account is restricted, the S02 ledger posts to it only under a restricted document,
    and History shows such documents and their lines only to ``payroll.read`` holders."""
    return register_document_type(
        DocumentType(
            f"{base.code}.salary",
            prefix,
            "restricted",
            base.reverse_capability,
            label=f"{base.label} (salary-paying account)",
        )
    )


SALARY_TWINS: Final = {
    base: _salary_twin(base, prefix)
    for base, prefix in (
        (PAYMENT, "PAYR"),
        (CASH_RECEIPT, "CSRR"),
        (CLASSIFICATION, "CRCR"),
        (TRANSFER, "TRFR"),
        (CORRECTION, "CCOR"),
    )
}


def document_type_for(base: DocumentType, *accounts: CashAccount) -> DocumentType:
    """``base``, or its restricted twin when the command moves a salary-paying account."""
    return SALARY_TWINS[base] if any(a.pays_salaries for a in accounts) else base


def _salary(*accounts: CashAccount) -> bool:
    return any(a.pays_salaries for a in accounts)


TRANSFER_CAPABILITIES: Final = ("money.pay", "money.receive")
# Advisory-lock namespace for external references (the database guard takes the same lock).
_REFERENCE_LOCK: Final = 2007
SALES_SOURCES: Final = frozenset({"bill_book", "external_system"})


def _invalid(message: str, field: str | None = None, next_action: str = "") -> ClinicError:
    return ClinicError(
        ErrorCode.INVALID_VALUE,
        message,
        field_errors={field: [message]} if field else None,
        suggested_next_action=next_action,
    )


def _clean(text: str, limit: int) -> str:
    return " ".join((text or "").split())[:limit]


REFERENCE_LIMIT: Final = 64
PAYEE_LIMIT: Final = 120


def text_and_key(text: str, limit: int, field: str) -> tuple[str, str]:
    """The text with spacing collapsed and its comparison key (case folded; punctuation and
    leading zeros stay, data model "Text identifiers"). Longer text is refused, never cut, so
    two values that share their first ``limit`` characters stay apart, and a key that case
    folding lengthens (``ß`` to ``ss``) is refused rather than overflowing its column."""
    cleaned = " ".join((text or "").split())
    key = cleaned.casefold()
    if len(cleaned) > limit or len(key) > limit:
        raise _invalid(f"At most {limit} characters.", field)
    return cleaned, key


def reference_key(text: str, field: str = "reference") -> str:
    return text_and_key(text, REFERENCE_LIMIT, field)[1]


# --- configuration (not postings) -------------------------------------------------------------


def open_cash_account(
    authority: Authority, *, code: str, name: str, kind: str, pays_salaries: bool = False
) -> CashAccount:
    """Create a ledger cash account and register it as a till or a bank account."""
    authority.require("clinic.configure")
    if kind not in {k for k, _ in CASH_KINDS}:
        raise _invalid("Choose a till or a bank account.", "kind")
    with transaction.atomic():
        # A salary-paying account's ledger account is restricted (G07-03), so its lines are
        # posted only under restricted documents and History hides them without payroll.read.
        account = ledger.create_account(
            authority, code=code, name=name, category="cash", restricted=pays_salaries
        )
        cash = CashAccount.objects.create(
            account=account, kind=kind, pays_salaries=pays_salaries, created_at=authority.at
        )
        AuditEvent.objects.create(
            at=authority.at,
            action="finance.cash_account.open",
            outcome="ok",
            classification="finance",
            actor=authority.user,
            change={"cash_account": str(cash.pk), "kind": kind, "pays_salaries": pays_salaries},
        )
    return cash


def add_expense_category(
    authority: Authority, *, code: str, name: str, expense_account: Account
) -> ExpenseCategory:
    """A permitted expense category booking into an operating-expense account."""
    authority.require("clinic.configure")
    cleaned_code, cleaned_name = _clean(code, 32), _clean(name, 120)
    if not cleaned_code or not cleaned_name:
        raise _invalid("Enter the category code and name.")
    if expense_account.category != "operating_expense" or expense_account.restricted:
        raise _invalid("An expense category books into an ordinary operating-expense account.")
    if ExpenseCategory.objects.filter(code=cleaned_code).exists():
        raise _invalid("That category code is already used.", "code")
    with transaction.atomic():
        category = ExpenseCategory.objects.create(
            code=cleaned_code,
            name=cleaned_name,
            expense_account=expense_account,
            created_at=authority.at,
        )
        AuditEvent.objects.create(
            at=authority.at,
            action="finance.expense_category.add",
            outcome="ok",
            classification="finance",
            actor=authority.user,
            change={"category": str(category.pk), "code": category.code},
        )
    return category


def control_account(category: str) -> Account:
    """The one active, ordinary account of a control category (D07-05); anything else is a
    configuration error, never a guess."""
    found = list(Account.objects.filter(category=category, is_active=True, restricted=False)[:2])
    if len(found) != 1:
        raise _invalid(
            f"The {category.replace('_', ' ')} account is not configured; nothing was posted.",
            next_action="Ask the maintainer to configure exactly one such account.",
        )
    return found[0]


def payee_named(name: str, at: Any) -> Payee:
    """The payee with this name (comparison key), created on first use."""
    cleaned, key = text_and_key(name, PAYEE_LIMIT, "payee")
    if not cleaned:
        raise _invalid("Enter the payee.", "payee")
    Payee.objects.bulk_create(
        [Payee(name=cleaned, name_key=key, created_at=at)], ignore_conflicts=True
    )
    return Payee.objects.get(name_key=key)


# --- reading cash -----------------------------------------------------------------------------


def guarded(capabilities: tuple[str, ...], *accounts: CashAccount) -> tuple[str, ...]:
    """A command's capabilities, plus ``cash.full`` when it touches a salary-paying account: its
    balance and movements are payroll-sensitive, so only a holder of ``cash.full`` posts there
    (and only they can learn from a refusal that it holds too little)."""
    if any(account.pays_salaries for account in accounts):
        return (*capabilities, "cash.full")
    return capabilities


def may_see(authority: Authority, cash: CashAccount) -> bool:
    """A shared account that pays salaries reveals pay through its balance and history: only a
    holder of ``cash.full`` sees them (contracts, "Capability model")."""
    return not cash.pays_salaries or authority.has("cash.full")


def recorded_balance(cash: CashAccount, *, through: date | None = None) -> int:
    """The posted journal's balance of the account (debits less credits), optionally through
    a posting date. Reversals are included as their own signed lines."""
    lines = JournalLine.objects.filter(account_id=cash.account_id)
    if through is not None:
        lines = lines.filter(journal__posting_date__lte=through)
    totals = lines.aggregate(d=Sum("debit_minor"), c=Sum("credit_minor"))
    return int(totals["d"] or 0) - int(totals["c"] or 0)


def posted_after(cash: CashAccount, cutoff: date) -> bool:
    """Whether the account's journal already has a line dated after ``cutoff``."""
    return JournalLine.objects.filter(
        account_id=cash.account_id, journal__posting_date__gt=cutoff
    ).exists()


def lock_accounts(accounts: Iterable[Account]) -> None:
    """Lock the command's accounts in one sorted batch before reading a balance."""
    ids = sorted({str(account.pk) for account in accounts})
    list(Account.objects.select_for_update().filter(pk__in=ids).order_by("id"))


def lowest_balance_from(cash: CashAccount, on: date) -> int:
    """The lowest balance the account's posted journal shows at the end of ``on`` or of any
    later posting date: what a cash-out dated ``on`` must not exceed."""
    rows = (
        JournalLine.objects.filter(account_id=cash.account_id)
        .values("journal__posting_date")
        .annotate(net=Sum("debit_minor") - Sum("credit_minor"))
        .order_by("journal__posting_date")
    )
    running, through_on, lowest_after = 0, 0, None
    for row in rows:
        running += int(row["net"])
        if row["journal__posting_date"] <= on:
            through_on = running
        elif lowest_after is None or running < lowest_after:
            lowest_after = running
    return through_on if lowest_after is None else min(through_on, lowest_after)


def open_shortfall(cash: CashAccount) -> int:
    """The shortfall (zero or more) the account's latest reviewed close found, not yet
    corrected: recorded cash that the count says is not in the till (G07-08). A later close
    awaiting review does not release it; once that close is reviewed, its own count decides
    (gate round 2, W3)."""
    reviewed = recording_order(
        CashClose.objects.filter(cash_account=cash, review__isnull=False)
    ).last()
    if reviewed is None:
        return 0
    return max(0, -correctable(reviewed))


def require_cash(
    cash: CashAccount, minor: int, *, on: date, field: str = "amount", counted: bool = True
) -> None:
    """Refuse a payment or transfer dated ``on`` that the account's recorded cash does not
    cover, then or on any later date (D07-04): a backdated payment cannot spend cash received
    after its date. With ``counted`` (all but corrections), a reviewed close's uncorrected
    shortfall is not spendable either: the count says that cash is not there.

    Call with the account locked. The message never states the balance, so a person without
    ``cash.full`` learns nothing more about a salary-paying account than "not enough".
    """
    available = lowest_balance_from(cash, on) - (open_shortfall(cash) if counted else 0)
    if available < minor:
        raise ClinicError(
            ErrorCode.INVALID_VALUE,
            f"The recorded cash in {cash.account.name} does not cover this; nothing was posted.",
            field_errors={field: ["More than the account's recorded cash."]},
            suggested_next_action=(
                "Record the missing cash receipt first, or close and review the account so an "
                "authorized correction can be posted."
            ),
        )


def refuse_before_opening(cash: CashAccount, *dates: date | None, field: str) -> None:
    """Refuse a posting that moves ``cash`` when any of ``dates`` (its posting date and its
    event date) is on or before the cutoff of the account's standing opening (S10): the opening
    is the balance at the end of the cutoff date, so the posting is already in it (wave board
    G10-20, D07-30). Call with the account locked (``lock_accounts``), the lock S10 posts the
    opening under, so an opening being posted is waited for and then seen."""
    cutoffs.refuse_on_or_before("cash_account", cash.pk, dates, field=field)


def _cash_account(cash_account_id: uuid.UUID | str, field: str) -> CashAccount:
    cash = (
        CashAccount.objects.select_related("account")
        .filter(pk=cash_account_id, account__is_active=True)
        .first()
    )
    if cash is None:
        raise _invalid("Choose one of the listed cash accounts.", field)
    return cash


def _money(amount: object, field: str = "amount") -> Money:
    if not isinstance(amount, Money):
        raise _invalid("Enter an amount.", field)
    if amount.minor <= 0:
        raise _invalid("Enter an amount above zero.", field)
    ledger.require_ledger_money(amount, ledger.ledger_currency())
    return amount


def _not_after(value: date | None, ctx: CommandContext, field: str) -> date:
    chosen = value or ctx.business_date
    if chosen > ctx.business_date:
        raise _invalid("This date cannot be in the future.", field)
    return chosen


def _lock_reference(namespace: str, key: str) -> None:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(%s, hashtext(%s))",
            [_REFERENCE_LOCK, f"{namespace}:{key}"],
        )


def _unreversed(rows: Any) -> Any:
    """Rows whose own document has not been reversed."""
    return rows.exclude(
        document_id__in=PostedDocument.objects.filter(reversal_of__isnull=False).values(
            "reversal_of_id"
        )
    )


def receipt_reference_taken(source: str, key: str) -> PostedDocument | None:
    """The live receipt or classification already holding this reference (call under the
    reference's advisory lock)."""
    receipt = _unreversed(
        CashReceipt.objects.filter(reference_source=source, reference_key=key)
    ).first()
    if receipt is not None:
        return PostedDocument.objects.get(pk=receipt.document_id)
    reversed_docs = PostedDocument.objects.filter(reversal_of__isnull=False).values(
        "reversal_of_id"
    )
    classification = (
        ReceiptClassification.objects.filter(reference_source=source, reference_key=key)
        .exclude(document_id__in=reversed_docs)
        .exclude(receipt__document_id__in=reversed_docs)
        .first()
    )
    if classification is not None:
        return PostedDocument.objects.get(pk=classification.document_id)
    return None


def current_class(receipt: CashReceipt) -> str:
    """``sales`` or ``unclassified``: the class at posting, or ``sales`` once a classification
    that is not reversed exists."""
    if receipt.classification == "sales":
        return "sales"
    live = _unreversed(ReceiptClassification.objects.filter(receipt=receipt)).exists()
    return "sales" if live else "unclassified"


# --- payments: the interface S06 and S08 reuse (D07-12) ---------------------------------------


def pay_out(
    posting: Posting,
    document: PostedDocument,
    *,
    cash: CashAccount,
    purpose: str,
    counterparty_kind: str,
    counterparty_id: uuid.UUID,
    amount: Money,
    payable: Account,
    allocations: Sequence[tuple[Obligation, Money]],
    paid_date: date,
    reference: str = "",
    advance: Account | None = None,
) -> Payment:
    """Pay ``amount`` out of ``cash`` to one counterparty under ``document``.

    ``document`` may be of any posted type the caller owns (S06's supplier payment, S08's pay
    run): the payment row belongs to it. A restricted document makes a restricted payment and
    settlement; a salary-paying ``cash`` account needs a restricted document
    (``document_type_for(PAYMENT, cash)`` gives S07's) and an actor holding ``cash.full``.

    Journal: payable debited by the allocated total and ``advance`` by any unallocated
    remainder (S06 only; without an advance account the allocations must cover the amount),
    cash credited by the amount; one settlement allocated to the obligations. The caller has
    opened ``document`` and every other document of its command, and locked the accounts with
    :func:`lock_accounts`; this function locks them again (already held) and checks the cash.
    """
    posting.require_own(document)
    restricted = document.classification == "restricted"
    if cash.pays_salaries:
        posting.ctx.authority.require("cash.full")
        if not restricted:
            raise _invalid(
                "A payment out of a salary-paying account is posted under a restricted document.",
                "cash_account",
            )
    lock_accounts([cash.account, payable, *([advance] if advance else [])])
    refuse_before_opening(cash, document.posting_date, paid_date, field="paid_date")
    require_cash(cash, amount.minor, on=document.posting_date)
    allocated = sum(part.minor for _, part in allocations)
    remainder = amount.minor - allocated
    if remainder < 0 or (remainder and advance is None):
        raise _invalid("The allocations must add up to the payment.", "amount")
    currency = ledger.ledger_currency()
    entries = []
    if allocated:
        entries.append(
            Entry(
                payable,
                debit=Money(allocated, currency),
                counterparty_kind=counterparty_kind,
                counterparty_id=counterparty_id,
            )
        )
    if remainder and advance is not None:
        entries.append(
            Entry(
                advance,
                debit=Money(remainder, currency),
                counterparty_kind=counterparty_kind,
                counterparty_id=counterparty_id,
            )
        )
    entries.append(Entry(cash.account, credit=amount))
    ledger.post_journal(posting, document, purpose="payment", entries=entries)
    settlement = ledger.open_settlement(
        posting,
        document,
        kind="payment",
        counterparty_kind=counterparty_kind,
        counterparty_id=counterparty_id,
        amount=amount,
        restricted=restricted,
    )
    if allocations:
        ledger.allocate(posting, document, settlement, allocations)
    return Payment.objects.create(
        document=document,
        purpose=purpose,
        cash_account=cash,
        settlement=settlement,
        amount_minor=amount.minor,
        currency_code=currency.code,
        paid_date=paid_date,
        reference=_clean(reference, 64),
        restricted=restricted,
    )


# --- expenses ---------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ExpenseInput:
    category_id: uuid.UUID | str
    payee: str
    amount: Money
    due_date: date | None = None
    documented_date: date | None = None
    reference: str = ""


def post_expense(
    ctx: CommandContext,
    *,
    key: object,
    expense: ExpenseInput,
    posting_date: date | None = None,
    pay_from: uuid.UUID | str | None = None,
) -> Outcome:
    """Recognize an expense once; with ``pay_from``, also pay it in full from that cash account
    as a second, linked document in the same transaction (the explicit combined action)."""
    amount = _money(expense.amount)
    category = (
        ExpenseCategory.objects.select_related("expense_account")
        .filter(pk=expense.category_id)
        .first()
    )
    if category is None:
        raise _invalid("Choose one of the listed categories.", "category")
    payee_name, payee_key = text_and_key(expense.payee, PAYEE_LIMIT, "payee")
    if not payee_name:
        raise _invalid("Enter the payee.", "payee")
    documented = _not_after(expense.documented_date, ctx, "documented_date")
    reference, key_text = text_and_key(expense.reference, REFERENCE_LIMIT, "reference")
    cash = _cash_account(pay_from, "pay_from") if pay_from is not None else None
    capabilities = (
        guarded(("expense.post", "money.pay"), cash) if cash is not None else ("expense.post",)
    )
    payload = {
        "category": category.pk,
        "payee": payee_key,
        "amount": amount,
        "due_date": expense.due_date,
        # The date as entered: blank stays blank, so a retry after midnight still replays.
        "documented_date": expense.documented_date,
        "reference": reference,
        "posting_date": posting_date,
        "pay_from": cash.pk if cash is not None else None,
    }

    def body(posting: Posting) -> Mapping[str, Any]:
        expense_id, payment_id = uuid.uuid4(), uuid.uuid4()
        expense_doc = posting.open_document(
            EXPENSE,
            source_kind=EXPENSE.code,
            source_id=expense_id,
            source_date=documented,
            posting_date=posting_date,
            reason=f"Expense: {category.name}",
        )
        payment_doc = None
        if cash is not None:
            payment_doc = posting.open_document(
                document_type_for(PAYMENT, cash),
                source_kind=PAYMENT.code,
                source_id=payment_id,
                source_date=expense_doc.posting_date,
                posting_date=expense_doc.posting_date,
                reason=f"Payment of {expense_doc.number}",
            )
        payable = control_account("expense_payable")
        lock_accounts(
            [category.expense_account, payable, *([cash.account] if cash is not None else [])]
        )
        if cash is not None:
            refuse_before_opening(cash, expense_doc.posting_date, field="posting_date")
            require_cash(cash, amount.minor, on=expense_doc.posting_date)
        payee = payee_named(payee_name, ctx.at)
        if key_text:
            _lock_reference(f"expense:{payee.pk}", key_text)
            taken = _unreversed(Expense.objects.filter(payee=payee, reference_key=key_text)).first()
            if taken is not None:
                number = PostedDocument.objects.get(pk=taken.document_id).number
                raise _invalid(
                    f"This payee's reference was already recorded as {number}.",
                    "reference",
                    "Open the earlier expense instead of recording it twice.",
                )
        obligation = ledger.recognize_obligation(
            posting,
            expense_doc,
            kind="expense",
            counterparty_kind="payee",
            counterparty_id=payee.pk,
            amount=amount,
            due_date=expense.due_date,
        )
        ledger.post_journal(
            posting,
            expense_doc,
            purpose="expense",
            entries=[
                Entry(category.expense_account, debit=amount),
                Entry(
                    payable,
                    credit=amount,
                    obligation=obligation,
                    counterparty_kind="payee",
                    counterparty_id=payee.pk,
                ),
            ],
        )
        Expense.objects.create(
            id=expense_id,
            document=expense_doc,
            category=category,
            payee=payee,
            obligation=obligation,
            amount_minor=amount.minor,
            currency_code=amount.currency.code,
            documented_date=documented,
            due_date=expense.due_date,
            reference=reference,
            reference_key=key_text,
        )
        result: dict[str, Any] = {"expense": expense_doc.number, "payment": None}
        if cash is not None and payment_doc is not None:
            payment = pay_out(
                posting,
                payment_doc,
                cash=cash,
                purpose="expense",
                counterparty_kind="payee",
                counterparty_id=payee.pk,
                amount=amount,
                payable=payable,
                allocations=[(obligation, amount)],
                paid_date=payment_doc.posting_date,
            )
            result["payment"] = payment_doc.number
            result["payment_id"] = str(payment.pk)
        return result

    return run_command(
        ctx,
        operation="finance.expense.post",
        key=key,
        payload=payload,
        capabilities=capabilities,
        classification="restricted" if cash is not None and cash.pays_salaries else "finance",
        body=body,
        restricted=cash is not None and cash.pays_salaries,
    )


def remaining_due(obligation: Obligation) -> int:
    return obligation.amount_minor - ledger.allocated_to(obligation)


def pay_expense(
    ctx: CommandContext,
    *,
    key: object,
    expense_id: uuid.UUID | str,
    cash_account_id: uuid.UUID | str,
    amount: Money,
    paid_date: date | None = None,
    posting_date: date | None = None,
    reference: str = "",
) -> Outcome:
    """Pay all or part of one posted expense from a cash account (a separate document)."""
    money = _money(amount)
    expense = Expense.objects.select_related("obligation", "payee").filter(pk=expense_id).first()
    if expense is None:
        raise _invalid("Choose one of the listed expenses.", "expense")
    cash = _cash_account(cash_account_id, "cash_account")
    paid = _not_after(paid_date, ctx, "paid_date")
    payload = {
        "expense": expense.pk,
        "cash_account": cash.pk,
        "amount": money,
        "paid_date": paid_date,
        "posting_date": posting_date,
        "reference": _clean(reference, 64),
    }

    def body(posting: Posting) -> Mapping[str, Any]:
        document = posting.open_document(
            document_type_for(PAYMENT, cash),
            source_kind=PAYMENT.code,
            source_id=uuid.uuid4(),
            source_date=paid,
            posting_date=posting_date,
            reason="Payment of an expense",
        )
        payable = Account.objects.filter(
            pk__in=JournalLine.objects.filter(obligation=expense.obligation).values("account_id")
        ).get()
        lock_accounts([payable, cash.account])
        payment = pay_out(
            posting,
            document,
            cash=cash,
            purpose="expense",
            counterparty_kind="payee",
            counterparty_id=expense.payee_id,
            amount=money,
            payable=payable,
            allocations=[(expense.obligation, money)],
            paid_date=paid,
            reference=reference,
        )
        return {"payment": document.number, "payment_id": str(payment.pk)}

    return run_command(
        ctx,
        operation="finance.expense.pay",
        key=key,
        payload=payload,
        capabilities=guarded(("money.pay",), cash),
        classification="restricted" if cash.pays_salaries else "finance",
        body=body,
        restricted=cash.pays_salaries,
    )


# --- cash receipts ----------------------------------------------------------------------------


def receive_cash(
    ctx: CommandContext,
    *,
    key: object,
    cash_account_id: uuid.UUID | str,
    amount: Money,
    reference_source: str = "",
    reference: str = "",
    received_date: date | None = None,
    posting_date: date | None = None,
) -> Outcome:
    """Record actual cash received. A bill-book or patient-system reference makes it a
    recorded sales receipt; a slip reference or none leaves it unclassified (D07-08). The same
    reference is never received twice while the earlier receipt stands."""
    money = _money(amount)
    cash = _cash_account(cash_account_id, "cash_account")
    source = reference_source or ""
    if source not in {"", "slip", *SALES_SOURCES}:
        raise _invalid("Choose one of the listed reference types.", "reference_source")
    text, key_text = text_and_key(reference, REFERENCE_LIMIT, "reference")
    if bool(source) != bool(key_text):
        raise _invalid(
            "Give the reference type and the reference together, or neither.", "reference"
        )
    classification = "sales" if source in SALES_SOURCES else "unclassified"
    received = _not_after(received_date, ctx, "received_date")
    payload = {
        "cash_account": cash.pk,
        "amount": money,
        "source": source,
        "reference": key_text,
        "received_date": received_date,
        "posting_date": posting_date,
    }

    def body(posting: Posting) -> Mapping[str, Any]:
        receipt_id = uuid.uuid4()
        document = posting.open_document(
            document_type_for(CASH_RECEIPT, cash),
            source_kind=CASH_RECEIPT.code,
            source_id=receipt_id,
            source_date=received,
            posting_date=posting_date,
            reason="Cash received",
        )
        control = control_account(
            "sales_receipt_control" if classification == "sales" else "unclassified_receipt_control"
        )
        lock_accounts([cash.account, control])
        refuse_before_opening(cash, document.posting_date, received, field="received_date")
        if key_text:
            _lock_reference(f"receipt:{source}", key_text)
            taken = receipt_reference_taken(source, key_text)
            if taken is not None:
                raise ClinicError(
                    ErrorCode.INVALID_VALUE,
                    f"This reference was already received as {taken.number}.",
                    field_errors={"reference": ["Already received."]},
                    suggested_next_action="Open the earlier receipt; nothing was posted.",
                )
        ledger.post_journal(
            posting,
            document,
            purpose="cash_receipt",
            entries=[Entry(cash.account, debit=money), Entry(control, credit=money)],
        )
        CashReceipt.objects.create(
            id=receipt_id,
            document=document,
            cash_account=cash,
            amount_minor=money.minor,
            currency_code=money.currency.code,
            received_date=received,
            classification=classification,
            reference_source=source,
            reference=text,
            reference_key=key_text,
        )
        return {"receipt": document.number, "classification": classification}

    return run_command(
        ctx,
        operation="finance.cash_receipt.post",
        key=key,
        payload=payload,
        capabilities=guarded(("money.receive",), cash),
        classification="restricted" if cash.pays_salaries else "finance",
        body=body,
        restricted=cash.pays_salaries,
    )


def classify_receipt(
    ctx: CommandContext,
    *,
    key: object,
    receipt_id: uuid.UUID | str,
    reference_source: str,
    reference: str,
    reason: str,
    posting_date: date | None = None,
) -> Outcome:
    """Classify an unclassified receipt as a recorded sales receipt, with the sales reference
    that is the cash evidence; the cash itself does not move."""
    receipt = CashReceipt.objects.filter(pk=receipt_id).first()
    if receipt is None:
        raise _invalid("Choose one of the listed receipts.", "receipt")
    if reference_source not in SALES_SOURCES:
        raise _invalid("Choose the bill book or the patient-entry system.", "reference_source")
    text, key_text = text_and_key(reference, REFERENCE_LIMIT, "reference")
    if not key_text:
        raise _invalid("Enter the sales reference.", "reference")
    cleaned_reason = _clean(reason, 300)
    if not cleaned_reason:
        raise _invalid("Give the reason for the classification.", "reason")
    payload = {
        "receipt": receipt.pk,
        "source": reference_source,
        "reference": key_text,
        "reason": cleaned_reason,
        "posting_date": posting_date,
    }

    def body(posting: Posting) -> Mapping[str, Any]:
        # The receipt's document first, as a reversal locks it, so the two serialize.
        original = PostedDocument.objects.select_for_update().get(pk=receipt.document_id)
        if PostedDocument.objects.filter(reversal_of=original).exists():
            raise _invalid("That receipt was reversed.", "receipt")
        if current_class(receipt) != "unclassified":
            raise ClinicError(
                ErrorCode.VERSION_CONFLICT,
                "This receipt is already classified.",
                suggested_next_action="Reload the list of unclassified receipts.",
            )
        document = posting.open_document(
            document_type_for(CLASSIFICATION, receipt.cash_account),
            source_kind=CLASSIFICATION.code,
            source_id=uuid.uuid4(),
            posting_date=posting_date,
            reason=cleaned_reason,
        )
        if document.posting_date < original.posting_date:
            raise _invalid(
                "A classification is not dated before the receipt it classifies.", "posting_date"
            )
        unclassified = control_account("unclassified_receipt_control")
        sales = control_account("sales_receipt_control")
        lock_accounts([unclassified, sales])
        _lock_reference(f"receipt:{reference_source}", key_text)
        taken = receipt_reference_taken(reference_source, key_text)
        if taken is not None:
            raise ClinicError(
                ErrorCode.INVALID_VALUE,
                f"This reference was already received as {taken.number}.",
                field_errors={"reference": ["Already received."]},
            )
        amount = Money(receipt.amount_minor, ledger.ledger_currency())
        ledger.post_journal(
            posting,
            document,
            purpose="classification",
            entries=[Entry(unclassified, debit=amount), Entry(sales, credit=amount)],
        )
        ReceiptClassification.objects.create(
            document=document,
            receipt=receipt,
            from_class="unclassified",
            to_class="sales",
            reference_source=reference_source,
            reference=text,
            reference_key=key_text,
        )
        # The receipt cannot be reversed while this classification stands.
        posting.depends_on(document, original, "classifies")
        return {"classification": document.number, "receipt": original.number}

    return run_command(
        ctx,
        operation="finance.cash_receipt.classify",
        key=key,
        payload=payload,
        capabilities=guarded(("money.receive",), receipt.cash_account),
        classification="restricted" if receipt.cash_account.pays_salaries else "finance",
        body=body,
        restricted=receipt.cash_account.pays_salaries,
    )


# --- internal transfers -----------------------------------------------------------------------


def transfer_cash(
    ctx: CommandContext,
    *,
    key: object,
    source_id: uuid.UUID | str,
    target_id: uuid.UUID | str,
    amount: Money,
    transfer_date: date | None = None,
    posting_date: date | None = None,
    reference: str = "",
) -> Outcome:
    """Move money between two cash accounts: one balanced journal, not income or expense."""
    money = _money(amount)
    source = _cash_account(source_id, "source")
    target = _cash_account(target_id, "target")
    if source.pk == target.pk:
        raise _invalid("Choose two different accounts.", "target")
    moved = _not_after(transfer_date, ctx, "transfer_date")
    payload = {
        "source": source.pk,
        "target": target.pk,
        "amount": money,
        "transfer_date": transfer_date,
        "posting_date": posting_date,
        "reference": _clean(reference, 64),
    }

    def body(posting: Posting) -> Mapping[str, Any]:
        transfer_id = uuid.uuid4()
        document = posting.open_document(
            document_type_for(TRANSFER, source, target),
            source_kind=TRANSFER.code,
            source_id=transfer_id,
            source_date=moved,
            posting_date=posting_date,
            reason="Internal transfer",
        )
        lock_accounts([source.account, target.account])
        for side in (source, target):
            refuse_before_opening(side, document.posting_date, moved, field="transfer_date")
        require_cash(source, money.minor, on=document.posting_date)
        ledger.post_journal(
            posting,
            document,
            purpose="transfer",
            entries=[Entry(target.account, debit=money), Entry(source.account, credit=money)],
        )
        CashTransfer.objects.create(
            id=transfer_id,
            document=document,
            source=source,
            target=target,
            amount_minor=money.minor,
            currency_code=money.currency.code,
            transfer_date=moved,
            reference=_clean(reference, 64),
        )
        return {"transfer": document.number}

    return run_command(
        ctx,
        operation="finance.cash_transfer.post",
        key=key,
        payload=payload,
        capabilities=guarded(TRANSFER_CAPABILITIES, source, target),
        classification="restricted" if _salary(source, target) else "finance",
        body=body,
        restricted=_salary(source, target),
    )


# --- cash close, review and correction --------------------------------------------------------


def close_capabilities(cash: CashAccount) -> tuple[str, ...]:
    return guarded(("cash.close",), cash)


def record_cash_close(
    ctx: CommandContext,
    *,
    key: object,
    cash_account_id: uuid.UUID | str,
    cutoff_date: date,
    counted: Money,
    evidence: str,
    posting_date: date | None = None,
) -> Outcome:
    """Record a count against the account's journal as it stands when the close is recorded
    (D07-13, D07-14; gate round 2, W1). Every journal line committed before the close is
    counted, whatever its date; a line recorded afterwards is a late entry for the next close.
    The cutoff is therefore on or after every posting date already on the account (a count
    dated before a recorded posting could not be compared with it) and after the previous
    close's cutoff (W2)."""
    cash = _cash_account(cash_account_id, "cash_account")
    if not isinstance(counted, Money):
        raise _invalid("Enter the counted amount.", "counted")
    if counted.minor < 0:
        raise _invalid("A counted amount is zero or more.", "counted")
    ledger.require_ledger_money(counted, ledger.ledger_currency())
    cutoff = _not_after(cutoff_date, ctx, "cutoff_date")
    cleaned_evidence = _clean(evidence, 120)
    if not cleaned_evidence:
        raise _invalid("Name the count sheet or other evidence.", "evidence")
    payload = {
        "cash_account": cash.pk,
        "cutoff": cutoff,
        "counted": counted,
        "evidence": cleaned_evidence,
        "posting_date": posting_date,
    }

    def body(posting: Posting) -> Mapping[str, Any]:
        document = posting.open_document(
            CASH_CLOSE,
            source_kind=CASH_CLOSE.code,
            source_id=uuid.uuid4(),
            source_date=cutoff,
            posting_date=posting_date,
            reason=f"Cash close through {cutoff:%Y-%m-%d}",
        )
        if cutoff > document.posting_date:
            raise _invalid("The cutoff cannot be after the posting date.", "cutoff_date")
        # The account's lock waits for postings in flight, so the expected amount includes
        # every journal committed before the close reads it (T13 race).
        lock_accounts([cash.account])
        posting.checkpoint("after_close_lock")
        # A count at or before the opening's cutoff is the opening itself (G10-20, D07-30).
        refuse_before_opening(cash, cutoff, field="cutoff_date")
        if CashClose.objects.filter(cash_account=cash, cutoff_date=cutoff).exists():
            raise ClinicError(
                ErrorCode.VERSION_CONFLICT,
                f"{cash.account.name} already has a close for {cutoff:%Y-%m-%d}.",
                field_errors={"cutoff_date": ["Already closed."]},
                suggested_next_action="Open that close; a recount is reviewed there.",
            )
        previous = latest_close(cash)
        if previous is not None and previous.cutoff_date > cutoff:
            raise _invalid(
                f"{cash.account.name} already has a close through "
                f"{previous.cutoff_date:%Y-%m-%d}; a later count needs a later cutoff.",
                "cutoff_date",
                next_action="Count the till again now and record that count.",
            )
        if posted_after(cash, cutoff):
            raise _invalid(
                f"{cash.account.name} already has postings dated after {cutoff:%Y-%m-%d}, so a "
                "count at that cutoff cannot be compared with its recorded cash.",
                "cutoff_date",
                next_action="Count the till again now and record that count with today's date.",
            )
        expected = recorded_balance(cash)
        close = CashClose.objects.create(
            document=document,
            cash_account=cash,
            cutoff_date=cutoff,
            expected_minor=expected,
            counted_minor=counted.minor,
            variance_minor=counted.minor - expected,
            currency_code=counted.currency.code,
            evidence=cleaned_evidence,
        )
        return {
            "close": document.number,
            "close_id": str(close.pk),
            "expected_minor": expected,
            "counted_minor": counted.minor,
            "variance_minor": close.variance_minor,
        }

    return run_command(
        ctx,
        operation="finance.cash_close.record",
        key=key,
        payload=payload,
        capabilities=close_capabilities(cash),
        classification="finance",
        body=body,
    )


def _close(close_id: uuid.UUID | str) -> CashClose:
    close = (
        CashClose.objects.select_related("cash_account__account", "document")
        .filter(pk=close_id)
        .first()
    )
    if close is None:
        raise _invalid("Choose one of the listed cash closes.", "close")
    return close


def review_cash_close(
    ctx: CommandContext, *, key: object, close_id: uuid.UUID | str, note: str = ""
) -> Outcome:
    """A second person reviews a close; the person who recorded it cannot (D07-15)."""
    close = _close(close_id)
    cleaned = _clean(note, 300)

    def body(posting: Posting) -> Mapping[str, Any]:
        locked = CashClose.objects.select_for_update().get(pk=close.pk)
        if close.document.posted_by_id == ctx.actor.pk:
            raise _invalid(
                "Maker and reviewer stay separate: you recorded this close, so another person "
                "with cash.close reviews it.",
            )
        if CashCloseReview.objects.filter(close=locked).exists():
            raise ClinicError(
                ErrorCode.VERSION_CONFLICT,
                "This close was already reviewed.",
                suggested_next_action="Reload the close.",
            )
        if superseded(locked):
            raise ClinicError(
                ErrorCode.VERSION_CONFLICT,
                "A later close of this account replaces this one; nothing was posted.",
                suggested_next_action="Review the account's latest close instead.",
            )
        document = posting.open_document(
            CLOSE_REVIEW,
            source_kind=CLOSE_REVIEW.code,
            source_id=locked.pk,
            reason=cleaned or "Cash close reviewed",
        )
        CashCloseReview.objects.create(document=document, close=locked, note=cleaned)
        return {"review": document.number, "close": close.document.number}

    return run_command(
        ctx,
        operation="finance.cash_close.review",
        key=key,
        payload={"close": close.pk, "note": cleaned},
        capabilities=close_capabilities(close.cash_account),
        classification="finance",
        body=body,
    )


def corrected_so_far(close: CashClose) -> int:
    """Signed total of the close's corrections that are not reversed."""
    total = _unreversed(CashCorrection.objects.filter(close=close)).aggregate(
        s=Sum("amount_minor")
    )["s"]
    return int(total or 0)


def recording_order(closes: QuerySet[CashClose]) -> QuerySet[CashClose]:
    """Closes in the order they were recorded: by document number (``CCL-000009`` before
    ``CCL-000010``). Two closes of one account are recorded under its lock, and a number is
    taken under its counter row's lock until commit, so numbers follow commit order."""
    return closes.order_by(Length("document__number"), "document__number")


def latest_close(cash: CashAccount) -> CashClose | None:
    return recording_order(CashClose.objects.filter(cash_account=cash)).last()


def superseded(close: CashClose) -> bool:
    """A later close of the same account replaces this one: its count already carries this
    close's open difference, so only the latest close is corrected (D07-16)."""
    latest = latest_close(close.cash_account)
    return latest is not None and latest.pk != close.pk


def correctable(close: CashClose) -> int:
    """What a correction of this close may still move toward its count, signed: the close's
    own difference as recorded (counted less the account's journal as it stood when the close
    was recorded, whatever the lines' dates), less its own corrections that stand (D07-16,
    G07-01/02, gate round 2 W1). Postings recorded after the close, whatever
    their date, and corrections of other closes never change it; the screen shows late postings
    for the next close. The ``clinic_correction_within`` trigger applies the same rule."""
    return close.variance_minor - corrected_so_far(close)


def carried_makers(close: CashClose) -> set[Any]:
    """Who recorded this close and the earlier closes of its account whose difference is still
    open and so carried into this one's count (back to the first earlier close with nothing
    open). None of them corrects this close: a correction would absorb their difference
    (G07-04)."""
    makers = {close.document.posted_by_id}
    closes = recording_order(
        CashClose.objects.filter(cash_account_id=close.cash_account_id).select_related("document")
    )
    for previous in reversed(list(closes)):
        if not _recorded_before(previous, close):
            continue
        if correctable(previous) == 0:
            break
        makers.add(previous.document.posted_by_id)
    return makers


def _recorded_before(first: CashClose, second: CashClose) -> bool:
    a, b = first.document.number, second.document.number
    return (len(a), a) < (len(b), b)


def correct_cash(
    ctx: CommandContext,
    *,
    key: object,
    close_id: uuid.UUID | str,
    amount: Money,
    reason: str,
    source: str,
    posting_date: date | None = None,
    expected_remaining: int | None = None,
) -> Outcome:
    """An authorized correction of the account's recorded cash towards the latest close's
    count, reviewed: in the direction of what that close still has to correct and never beyond
    it (``correctable``), with a reason and a source, by someone who recorded neither this close
    nor an earlier one whose open difference it carries. ``expected_remaining`` is the signed
    amount the screen showed: a different figure now refuses (VERSION_CONFLICT) rather than
    posting under a reason written for another amount or direction (G07-06). It is posted now,
    in the open period; the close itself never changes (D07-16)."""
    close = _close(close_id)
    money = _money(amount)
    cleaned_reason, cleaned_source = _clean(reason, 300), _clean(source, 120)
    if not cleaned_reason:
        raise _invalid("Give the reason for the correction.", "reason")
    if not cleaned_source:
        raise _invalid("Name the source that supports the correction.", "source")
    cash = close.cash_account
    payload = {
        "close": close.pk,
        "amount": money,
        "reason": cleaned_reason,
        "source": cleaned_source,
        "posting_date": posting_date,
        "expected_remaining": expected_remaining,
    }

    def body(posting: Posting) -> Mapping[str, Any]:
        locked = CashClose.objects.select_for_update().get(pk=close.pk)
        if not CashCloseReview.objects.filter(close=locked).exists():
            raise _invalid(
                "A cash close is reviewed by a second person before it is corrected.",
                next_action="Ask another person with cash.close to review the close.",
            )
        if close.document.posted_by_id == ctx.actor.pk:
            raise _invalid(
                "Maker and corrector stay separate: you recorded this close, so another person "
                "with cash.close posts its correction.",
            )
        document = posting.open_document(
            document_type_for(CORRECTION, cash),
            source_kind=CORRECTION.code,
            source_id=uuid.uuid4(),
            posting_date=posting_date,
            reason=cleaned_reason,
        )
        control = control_account("correction_control")
        # Under the account's lock: a close of the account being recorded, a posting and
        # another correction wait, or are seen.
        lock_accounts([cash.account, control])
        refuse_before_opening(cash, document.posting_date, field="posting_date")
        if superseded(locked):
            raise ClinicError(
                ErrorCode.VERSION_CONFLICT,
                "A later close of this account replaces this one; nothing was posted.",
                suggested_next_action="Open the account's latest close and correct that one.",
            )
        if ctx.actor.pk in carried_makers(locked):
            raise _invalid(
                "Maker and corrector stay separate: you recorded an earlier close whose "
                "difference this correction would absorb.",
            )
        remaining = correctable(locked)
        if expected_remaining is not None and expected_remaining != remaining:
            raise ClinicError(
                ErrorCode.VERSION_CONFLICT,
                "What this close has left to correct changed since you opened it; nothing was "
                "posted.",
                suggested_next_action="Reload the close and check the amount and direction.",
            )
        if remaining == 0:
            raise _invalid("Nothing of this close is left to correct.", "amount")
        if money.minor > abs(remaining):
            raise _invalid(
                "A correction never goes beyond what is still uncorrected "
                f"({abs(remaining)} minor units).",
                "amount",
            )
        signed = money.minor if remaining > 0 else -money.minor
        if signed < 0:
            require_cash(cash, money.minor, on=document.posting_date, counted=False)
        entries = (
            [Entry(cash.account, debit=money), Entry(control, credit=money)]
            if signed > 0
            else [Entry(control, debit=money), Entry(cash.account, credit=money)]
        )
        ledger.post_journal(posting, document, purpose="cash_correction", entries=entries)
        CashCorrection.objects.create(
            document=document,
            close=locked,
            cash_account=cash,
            amount_minor=signed,
            currency_code=money.currency.code,
            reason=cleaned_reason,
            source=cleaned_source,
        )
        return {"correction": document.number, "close": close.document.number, "amount": signed}

    return run_command(
        ctx,
        operation="finance.cash_close.correct",
        key=key,
        payload=payload,
        capabilities=close_capabilities(cash),
        classification="restricted" if cash.pays_salaries else "finance",
        body=body,
        restricted=cash.pays_salaries,
    )
