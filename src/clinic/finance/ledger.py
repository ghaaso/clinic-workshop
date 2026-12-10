"""The finance ledger: the only code that writes journals, obligations and allocations.

Called by typed posting commands inside :func:`clinic.operations.kernel.run_command`
(data model, "Monetary engine"). Rules enforced here and again in the database:

- One currency (G00-08): every amount must be in the currency stored in ClinicConfig, which
  must equal the running settings; anything else is CURRENCY_MISMATCH before any write, and a
  trigger refuses a stored row in another currency.
- A journal has at least two lines, each exactly one positive side, and debits equal credits;
  checked here (a typed error) and by a deferred constraint trigger at commit.
- Locks: accounts in sorted ID order, then settlements, then obligations in sorted ID order
  (the global order: documents, stock, accounts, obligations and allocations). A command that
  allocates more than once first calls :func:`lock_allocation_plan`, after its journals, so its
  settlements and obligations are each locked in one sorted batch (review R5).
- Allocation: per obligation and per settlement the allocated total stays between zero and
  the amount (ALLOCATION_EXCEEDS_DUE); counterparties must match; nothing is allocated to or
  from a reversed document. The allocating document depends on the obligation's document, so
  that document cannot be reversed until the allocation is released.
- Restricted accounts and obligations (pay) are used only by restricted documents.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Final

from django.conf import settings
from django.db.models import Sum

from clinic.finance.models import (
    ACCOUNT_CATEGORY_NAMES,
    Account,
    Allocation,
    CashAccount,
    Journal,
    JournalLine,
    Obligation,
    ReceiptClassification,
    Settlement,
)
from clinic.identity.permissions import Authority
from clinic.operations import config
from clinic.operations.kernel import Posting
from clinic.operations.models import AuditEvent, ClinicConfig, PostedDocument
from clinic.shared.errors import ClinicError, ErrorCode
from clinic.shared.money import Currency, Money

ALLOCATES_TO: Final = "allocates_to"
ALLOCATES_FROM: Final = "allocates_from"


def _invalid(message: str) -> ClinicError:
    return ClinicError(ErrorCode.INVALID_VALUE, message)


# --- currency ---------------------------------------------------------------------------------


def ledger_currency() -> Currency:
    """The one currency of every stored amount: ClinicConfig's, equal to the running settings."""
    running: Currency = settings.CLINIC_CURRENCY
    stored = (
        ClinicConfig.objects.filter(singleton=True)
        .values_list("currency_code", "currency_exponent")
        .first()
    )
    if stored is not None and stored != (running.code, running.exponent):
        raise ClinicError(
            ErrorCode.CURRENCY_MISMATCH,
            f"Amounts are stored in {stored[0]}, but the system is configured for "
            f"{running.code}; nothing was posted.",
            suggested_next_action="Ask the maintainer; the currency is never changed silently.",
        )
    row = config.current()
    return Currency(row.currency_code, row.currency_exponent)


def require_ledger_money(amount: Money, currency: Currency) -> int:
    """The minor units of ``amount`` if it is in the ledger currency, else CURRENCY_MISMATCH."""
    if not isinstance(amount, Money):
        raise _invalid("An amount must be a Money value.")
    if amount.currency != currency:
        raise ClinicError(
            ErrorCode.CURRENCY_MISMATCH,
            f"This clinic records amounts in {currency.code} only.",
            suggested_next_action="Enter the amount in the clinic's currency; no conversion.",
        )
    return amount.minor


# --- accounts ---------------------------------------------------------------------------------


def create_account(
    authority: Authority, *, code: str, name: str, category: str, restricted: bool = False
) -> Account:
    """Add a ledger account (configuration, not posting); needs ``clinic.configure``."""
    authority.require("clinic.configure")
    cleaned_code, cleaned_name = " ".join(code.split()), " ".join(name.split())
    if not cleaned_code or not cleaned_name:
        raise _invalid("Enter the account code and name.")
    if category not in ACCOUNT_CATEGORY_NAMES:
        raise _invalid("Choose one of the listed account categories.")
    if Account.objects.filter(code=cleaned_code).exists():
        raise _invalid("That account code is already used.")
    currency = ledger_currency()
    account = Account.objects.create(
        code=cleaned_code[:32],
        name=cleaned_name[:120],
        category=category,
        currency_code=currency.code,
        restricted=restricted,
        created_at=authority.at,
    )
    AuditEvent.objects.create(
        at=authority.at,
        action="finance.account.create",
        outcome="ok",
        classification="restricted" if restricted else "finance",
        actor=authority.user,
        change={"account": str(account.pk), "code": account.code, "category": category},
    )
    return account


# --- journals ---------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Entry:
    """One journal line: ``debit`` or ``credit`` (exactly one), positive, ledger currency."""

    account: Account
    debit: Money | None = None
    credit: Money | None = None
    obligation: Obligation | None = None
    counterparty_kind: str = ""
    counterparty_id: uuid.UUID | None = None


def _restricted_allowed(document: PostedDocument, restricted: bool) -> None:
    if restricted and document.classification != "restricted":
        raise _invalid("Restricted accounts and obligations need a restricted document.")


def post_journal(
    posting: Posting, document: PostedDocument, *, purpose: str, entries: Sequence[Entry]
) -> Journal:
    """Post one balanced journal for ``document``; refuse anything unbalanced or foreign."""
    posting.require_own(document)
    currency = ledger_currency()
    if len(entries) < 2:
        raise _invalid("A journal needs at least two lines.")
    debit_total = credit_total = 0
    for entry in entries:
        sides = [side for side in (entry.debit, entry.credit) if side is not None]
        if len(sides) != 1:
            raise _invalid("Each journal line is either a debit or a credit.")
        minor = require_ledger_money(sides[0], currency)
        if minor <= 0:
            raise _invalid("Journal amounts are positive; the side gives the direction.")
        if entry.debit is not None:
            debit_total += minor
        else:
            credit_total += minor
    if debit_total != credit_total:
        raise _invalid("The journal does not balance: debits must equal credits.")
    account_ids = sorted({str(entry.account.pk) for entry in entries})
    locked = {
        str(account.pk): account
        for account in Account.objects.select_for_update().filter(pk__in=account_ids).order_by("id")
    }
    for account in locked.values():
        if not account.is_active:
            raise _invalid(f"Account {account.code} is not active.")
        if account.currency_code != currency.code:
            raise ClinicError(
                ErrorCode.CURRENCY_MISMATCH, f"Account {account.code} is in another currency."
            )
        _restricted_allowed(document, account.restricted)
    revision = Journal.objects.filter(document=document, purpose=purpose).count() + 1
    journal = Journal.objects.create(
        document=document,
        purpose=purpose,
        revision=revision,
        currency_code=currency.code,
        posting_date=document.posting_date,
        posted_at=posting.ctx.at,
    )
    JournalLine.objects.bulk_create(
        [
            JournalLine(
                journal=journal,
                line_no=number,
                account=locked[str(entry.account.pk)],
                debit_minor=entry.debit.minor if entry.debit is not None else 0,
                credit_minor=entry.credit.minor if entry.credit is not None else 0,
                currency_code=currency.code,
                obligation=entry.obligation,
                counterparty_kind=entry.counterparty_kind,
                counterparty_id=entry.counterparty_id,
            )
            for number, entry in enumerate(entries, start=1)
        ]
    )
    posting.checkpoint("after_journal")
    return journal


# --- obligations, settlements, allocations ----------------------------------------------------


def recognize_obligation(
    posting: Posting,
    document: PostedDocument,
    *,
    kind: str,
    counterparty_kind: str,
    counterparty_id: uuid.UUID,
    amount: Money,
    due_date: date | None = None,
    restricted: bool = False,
) -> Obligation:
    posting.require_own(document)
    currency = ledger_currency()
    minor = require_ledger_money(amount, currency)
    if minor <= 0:
        raise _invalid("An obligation amount is positive.")
    _restricted_allowed(document, restricted)
    return Obligation.objects.create(
        document=document,
        kind=kind,
        counterparty_kind=counterparty_kind,
        counterparty_id=counterparty_id,
        amount_minor=minor,
        currency_code=currency.code,
        due_date=due_date,
        restricted=restricted,
    )


def open_settlement(
    posting: Posting,
    document: PostedDocument,
    *,
    kind: str,
    counterparty_kind: str,
    counterparty_id: uuid.UUID,
    amount: Money,
    restricted: bool = False,
) -> Settlement:
    posting.require_own(document)
    currency = ledger_currency()
    minor = require_ledger_money(amount, currency)
    if minor <= 0:
        raise _invalid("A settlement amount is positive.")
    _restricted_allowed(document, restricted)
    return Settlement.objects.create(
        document=document,
        kind=kind,
        counterparty_kind=counterparty_kind,
        counterparty_id=counterparty_id,
        amount_minor=minor,
        currency_code=currency.code,
        restricted=restricted,
    )


def allocated_to(obligation: Obligation) -> int:
    total = Allocation.objects.filter(obligation=obligation).aggregate(s=Sum("amount_minor"))["s"]
    return int(total or 0)


def allocated_from(settlement: Settlement) -> int:
    total = Allocation.objects.filter(settlement=settlement).aggregate(s=Sum("amount_minor"))["s"]
    return int(total or 0)


def _reversed(document_id: uuid.UUID) -> bool:
    return PostedDocument.objects.filter(reversal_of_id=document_id).exists()


def lock_allocation_plan(plan: Iterable[tuple[Settlement, Iterable[Obligation]]]) -> None:
    """Lock every settlement, then every obligation, that a command's allocations will use.

    Without it, two commands allocating the same rows in a different order (settlement A then
    B, against B then A) could each hold one settlement and wait for the other.
    """
    steps = [(settlement, list(targets)) for settlement, targets in plan]
    settlements = sorted({str(settlement.pk) for settlement, _ in steps})
    obligations = sorted({str(obligation.pk) for _, targets in steps for obligation in targets})
    list(Settlement.objects.select_for_update().filter(pk__in=settlements).order_by("id"))
    list(Obligation.objects.select_for_update().filter(pk__in=obligations).order_by("id"))


def allocate(
    posting: Posting,
    document: PostedDocument,
    settlement: Settlement,
    targets: Sequence[tuple[Obligation, Money]],
) -> list[Allocation]:
    """Apply parts of ``settlement`` to obligations of the same counterparty."""
    posting.require_own(document)
    currency = ledger_currency()
    if not targets:
        raise _invalid("Choose at least one obligation to allocate to.")
    locked_settlement = Settlement.objects.select_for_update().get(pk=settlement.pk)
    ids = sorted({str(obligation.pk) for obligation, _ in targets})
    if len(ids) != len(targets):
        raise _invalid("Each obligation appears once in an allocation.")
    obligations = {
        str(row.pk): row
        for row in Obligation.objects.select_for_update().filter(pk__in=ids).order_by("id")
    }
    if _reversed(locked_settlement.document_id):
        raise _invalid("That payment or credit was reversed.")
    _restricted_allowed(document, locked_settlement.restricted)
    free = locked_settlement.amount_minor - allocated_from(locked_settlement)
    rows: list[Allocation] = []
    for target, amount in targets:
        obligation = obligations[str(target.pk)]
        minor = require_ledger_money(amount, currency)
        if minor <= 0:
            raise _invalid("Allocation amounts are positive.")
        if (obligation.counterparty_kind, obligation.counterparty_id) != (
            locked_settlement.counterparty_kind,
            locked_settlement.counterparty_id,
        ):
            raise _invalid("A payment or credit is allocated only to the same counterparty.")
        if _reversed(obligation.document_id):
            raise _invalid("That obligation's document was reversed.")
        _restricted_allowed(document, obligation.restricted)
        due = obligation.amount_minor - allocated_to(obligation)
        if minor > due or minor > free:
            raise ClinicError(
                ErrorCode.ALLOCATION_EXCEEDS_DUE,
                "This exceeds the remaining amount due or the unallocated amount.",
                field_errors={str(obligation.pk): [f"Remaining due {due}; unallocated {free}."]},
                suggested_next_action="Refresh the amounts; choose an advance explicitly.",
            )
        free -= minor
        rows.append(
            Allocation.objects.create(
                document=document,
                settlement=locked_settlement,
                obligation=obligation,
                amount_minor=minor,
                currency_code=currency.code,
            )
        )
        posting.depends_on(document, obligation.document, ALLOCATES_TO)
        posting.depends_on(
            document,
            PostedDocument.objects.get(pk=locked_settlement.document_id),
            ALLOCATES_FROM,
        )
    posting.checkpoint("after_allocations")
    return rows


# --- reversal ---------------------------------------------------------------------------------


def reverse_finance(posting: Posting, original: PostedDocument, reversal: PostedDocument) -> int:
    """Mirror every journal of ``original`` and release its allocations under ``reversal``.

    Refused (DEPENDENT_POSTINGS) while another document still holds allocations against an
    obligation or settlement that ``original`` created. Returns the number of journals.
    """
    posting.require_own(reversal)
    journals = list(Journal.objects.filter(document=original).order_by("purpose", "revision"))
    if journals:
        ledger_currency()
    account_ids = sorted(
        {
            str(a)
            for a in JournalLine.objects.filter(journal__in=journals).values_list(
                "account_id", flat=True
            )
        }
    )
    _require_salary_authority(posting, original, account_ids)
    list(Account.objects.select_for_update().filter(pk__in=account_ids).order_by("id"))
    own_allocations = list(
        Allocation.objects.filter(document=original, reversal_of__isnull=True).order_by("id")
    )
    # Settlements before obligations, as ``allocate`` locks them (review R4): the original's own
    # settlements and the ones its allocations drew on, in one sorted batch.
    settlement_ids = sorted(
        {
            str(pk)
            for pk in Settlement.objects.filter(document=original).values_list("pk", flat=True)
        }
        | {str(a.settlement_id) for a in own_allocations}
    )
    locked_settlements = list(
        Settlement.objects.select_for_update().filter(pk__in=settlement_ids).order_by("id")
    )
    own_settlements = [row for row in locked_settlements if row.document_id == original.pk]
    touched = sorted(
        {str(row.pk) for row in Obligation.objects.filter(document=original)}
        | {str(a.obligation_id) for a in own_allocations}
    )
    obligations = list(Obligation.objects.select_for_update().filter(pk__in=touched).order_by("id"))
    for allocation in own_allocations:
        Allocation.objects.create(
            document=reversal,
            settlement_id=allocation.settlement_id,
            obligation_id=allocation.obligation_id,
            amount_minor=-allocation.amount_minor,
            currency_code=allocation.currency_code,
            reversal_of=allocation,
        )
    for obligation in obligations:
        if obligation.document_id == original.pk and allocated_to(obligation) != 0:
            raise ClinicError(
                ErrorCode.DEPENDENT_POSTINGS,
                "Payments or credits are still allocated to this document.",
                suggested_next_action="Release those allocations first; nothing was changed.",
            )
    for settlement in own_settlements:
        if allocated_from(settlement) != 0:
            raise ClinicError(
                ErrorCode.DEPENDENT_POSTINGS,
                "This payment or credit is still allocated by another document.",
                suggested_next_action="Release those allocations first; nothing was changed.",
            )
    for journal in journals:
        mirror = Journal.objects.create(
            document=reversal,
            purpose=journal.purpose,
            revision=journal.revision,
            currency_code=journal.currency_code,
            posting_date=reversal.posting_date,
            reversal_of=journal,
            posted_at=posting.ctx.at,
        )
        JournalLine.objects.bulk_create(
            [
                JournalLine(
                    journal=mirror,
                    line_no=line.line_no,
                    account_id=line.account_id,
                    debit_minor=line.credit_minor,
                    credit_minor=line.debit_minor,
                    currency_code=line.currency_code,
                    obligation_id=line.obligation_id,
                    counterparty_kind=line.counterparty_kind,
                    counterparty_id=line.counterparty_id,
                )
                for line in journal.lines.order_by("line_no")
            ]
        )
    _require_cash_not_negative(account_ids)
    if journals or own_allocations:
        posting.checkpoint("after_journal")
    return len(journals)


def _require_salary_authority(
    posting: Posting, original: PostedDocument, account_ids: Sequence[str]
) -> None:
    """S07 (D07-11): reversing a document that moved a salary-paying cash account needs
    ``cash.full``, as posting it did, and so does reversing the classification of a receipt
    into such an account, whose lines sit on control accounts (G07-10); checked before any
    balance is read, so a refusal tells a non-holder nothing about that account."""
    if posting.ctx.authority.has("cash.full"):
        return
    salary = CashAccount.objects.filter(account_id__in=account_ids, pays_salaries=True).exists()
    salary = (
        salary
        or ReceiptClassification.objects.filter(
            document=original, receipt__cash_account__pays_salaries=True
        ).exists()
    )
    if salary:
        raise ClinicError(
            ErrorCode.FORBIDDEN,
            "Reversing this needs the full cash permission.",
            suggested_next_action="Ask a holder of cash.full; nothing was changed.",
        )


def _require_cash_not_negative(account_ids: Sequence[str]) -> None:
    """S07 (D07-04): a reversal never leaves a registered cash account below zero, for example
    a receipt whose cash was already paid out. The accounts are locked by the caller; the
    deferred database check would refuse it at commit, this gives the person a reason."""
    registered = CashAccount.objects.filter(account_id__in=account_ids).select_related("account")
    for cash in registered:
        totals = JournalLine.objects.filter(account_id=cash.account_id).aggregate(
            d=Sum("debit_minor"), c=Sum("credit_minor")
        )
        if int(totals["d"] or 0) - int(totals["c"] or 0) < 0:
            raise ClinicError(
                ErrorCode.INVALID_VALUE,
                f"Reversing this would leave less than nothing recorded in {cash.account.name}.",
                suggested_next_action=(
                    "Reverse the later payment or transfer out of that account first; nothing "
                    "was changed."
                ),
            )
