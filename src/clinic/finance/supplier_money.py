"""S06 supplier money: credits, opening balances, payments, applications and refunds.

Implementation plan S06; data model "Monetary engine" and "Opening entries"; S06 decision
record (D06-07 onwards). Every posting runs through
:func:`clinic.operations.kernel.run_command` and writes money only through
:mod:`clinic.finance.ledger`; the typed rows here say what a journal was for. Journals:

==============================  ===============================  ===============================
Command                         Debit                            Credit
==============================  ===============================  ===============================
Supplier credit                 supplier payable                 purchases control
Opening payable                 opening control                  supplier payable (obligation)
Opening advance                 supplier advance                 opening control
Opening credit                  supplier payable                 opening control
Supplier payment (S07 pay_out)  payable (allocated), advance     cash
                                (an explicit remainder)
Advance applied                 supplier payable                 supplier advance
Credit applied                  (no journal: allocations only)
Refund of an advance            cash                             supplier advance
Refund of a credit              cash                             supplier payable
==============================  ===============================  ===============================

A credit or credit opening is a settlement: the payable is debited by its whole amount at once,
and the part not yet applied to an invoice stays visible as an unapplied credit, so

    supplier payable (credit - debit) = remaining due on invoices and payable openings
                                        - unapplied credits

and supplier advance (debit - credit) = unapplied payment remainders and opening advances,
for every supplier. Only payments and refunds move cash, and nothing here moves stock.

Locks follow S02's global order (D02-08): the draft, then the supplier row (it serializes the
supplier's references, openings, applications, and every dated document against the opening
cutoff), then the document's period and number, accounts, settlements and obligations.

An opening balance at a cutoff contains everything that happened by then. So, under the
supplier row lock, an invoice, credit, payment or refund dated on or before a standing
opening's cutoff is refused, and an opening is refused while one dated on or before its cutoff
stands, whichever is entered first (root gate G06-01; the database checks both directions).
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any, Final

from django.db import transaction
from django.db.models import QuerySet
from django.utils import timezone

from clinic.finance import cash, ledger, supplier_returns
from clinic.finance.cash import control_account
from clinic.finance.ledger import Entry
from clinic.finance.models import (
    CREDIT_BASES,
    OPENING_BASES,
    OPENING_KINDS,
    Account,
    CashAccount,
    Obligation,
    Payment,
    Settlement,
    SettlementApplication,
    SupplierCredit,
    SupplierInvoice,
    SupplierOpening,
    SupplierRefund,
)
from clinic.finance.suppliers import (
    SUPPLIER,
    _actor,
    _clean,
    _invalid,
    _money,
    _reference,
    live,
    posted_reference,
    refuse_before_opening,
    supplier_named,
)
from clinic.identity.permissions import Authority
from clinic.operations import cutoffs, drafts
from clinic.operations.kernel import (
    CommandContext,
    DocumentType,
    Outcome,
    Posting,
    register_document_type,
    run_command,
)
from clinic.operations.models import PostedDocument
from clinic.purchasing.models import Supplier
from clinic.shared.errors import ClinicError, ErrorCode
from clinic.shared.money import Money

SUPPLIER_CREDIT: Final = register_document_type(
    DocumentType(
        "finance.supplier_credit", "SCR", "finance", "credit.post", label="Supplier credit"
    )
)
SUPPLIER_OPENING: Final = register_document_type(
    DocumentType(
        "finance.supplier_opening",
        "SOB",
        "finance",
        "invoice.post",
        label="Supplier opening balance",
    )
)
SUPPLIER_PAYMENT: Final = register_document_type(
    DocumentType(
        "finance.supplier_payment", "SPY", "finance", "money.pay", label="Supplier payment"
    )
)
ADVANCE_APPLICATION: Final = register_document_type(
    DocumentType(
        "finance.supplier_advance_application",
        "AAP",
        "finance",
        "money.pay",
        label="Supplier advance applied",
    )
)
CREDIT_APPLICATION: Final = register_document_type(
    DocumentType(
        "finance.supplier_credit_application",
        "CAP",
        "finance",
        "credit.post",
        label="Supplier credit applied",
    )
)
SUPPLIER_REFUND: Final = register_document_type(
    DocumentType(
        "finance.supplier_refund", "SRF", "finance", "money.receive", label="Supplier refund"
    )
)
CREDIT_POST: Final = "credit.post"
MONEY_PAY: Final = "money.pay"
MONEY_RECEIVE: Final = "money.receive"
EVIDENCE_LIMIT: Final = 300
# Who enters and posts an opening, by kind (D06-08): the capability of the document it stands
# for. Reversing any opening needs invoice.post (the document type's reverse capability).
OPENING_CAPABILITY: Final = {
    "payable": "invoice.post",
    "advance": "money.pay",
    "credit": CREDIT_POST,
}
SETTLED_KINDS: Final = ("supplier_invoice", "opening")


# --- what a supplier owes and holds -----------------------------------------------------------


def payable_obligations(supplier: Supplier) -> QuerySet[Obligation]:
    """Standing supplier invoices and payable openings of ``supplier``: what a payment, credit
    or advance may be applied to."""
    rows = Obligation.objects.filter(
        counterparty_kind=SUPPLIER, counterparty_id=supplier.pk, kind__in=SETTLED_KINDS
    )
    ordered: QuerySet[Obligation] = live(rows).order_by(
        "due_date", "document__posted_at", "document__number"
    )
    return ordered


def remaining_due(obligation: Obligation) -> int:
    return obligation.amount_minor - ledger.allocated_to(obligation)


def _targets(
    supplier: Supplier, allocations: Sequence[tuple[uuid.UUID | str, Money]]
) -> list[tuple[Obligation, Money]]:
    found = {str(row.pk): row for row in payable_obligations(supplier)}
    targets = []
    for obligation_id, amount in allocations:
        obligation = found.get(str(obligation_id))
        if obligation is None:
            raise _invalid(
                "Choose one of this supplier's open invoices or opening balances.", "allocations"
            )
        targets.append((obligation, _money(amount, "allocations")))
    return targets


def _supplier_entry(
    account: Account,
    supplier: Supplier,
    *,
    debit: Money | None = None,
    credit: Money | None = None,
    obligation: Obligation | None = None,
) -> Entry:
    """A journal line naming the supplier as its counterparty."""
    return Entry(
        account, debit=debit, credit=credit, obligation=obligation, counterparty_kind=SUPPLIER,
        counterparty_id=supplier.pk,
    )  # fmt: skip


def _evidence(text: str) -> str:
    cleaned = _clean(text, EVIDENCE_LIMIT, "evidence")
    if not cleaned:
        raise _invalid("Say what document or record shows this.", "evidence")
    return cleaned


def _not_future(value: date, at: Any, field_name: str) -> date:
    if value > timezone.localdate(at):
        raise _invalid("This date cannot be in the future.", field_name)
    return value


# --- supplier credits -------------------------------------------------------------------------


def credit_reference_taken(supplier: Supplier, key: str) -> PostedDocument | None:
    """The standing credit of ``supplier`` with this reference key (call under its row lock)."""
    found = live(SupplierCredit.objects.filter(supplier=supplier, reference_key=key)).first()
    return PostedDocument.objects.get(pk=found.document_id) if found is not None else None


def _credit_links(
    return_links: Sequence[Sequence[Any]], money: Money
) -> list[tuple[uuid.UUID, object, Money]]:
    """``(line, quantity[, part])`` with each part stated, or the whole credit for a single
    link that leaves it out (review R3)."""
    links: list[tuple[uuid.UUID, object, Money]] = []
    for entry in return_links:
        if len(entry) not in {2, 3}:
            raise _invalid("Name each returned line and its quantity.", "return_links")
        part = entry[2] if len(entry) == 3 else None
        if part is None and len(return_links) > 1:
            raise _invalid(
                "Say how much of the credit each returned line accounts for.", "return_links"
            )
        links.append((uuid.UUID(str(entry[0])), entry[1], _money(part or money)))
    if sum(part.minor for _, _, part in links) > money.minor:
        raise _invalid("The returned lines account for more than the credit.", "return_links")
    return links


def post_credit(
    ctx: CommandContext,
    *,
    key: object,
    supplier_id: uuid.UUID | str,
    reference: str,
    credit_date: date,
    amount: Money,
    basis: str,
    evidence: str,
    allocations: Sequence[tuple[uuid.UUID | str, Money]] = (),
    return_links: Sequence[
        tuple[uuid.UUID | str, object] | tuple[uuid.UUID | str, object, Money]
    ] = (),
    posting_date: date | None = None,
) -> Outcome:
    """Recognize a supplier's credit note (UI-35): the payable falls by its amount; the parts
    in ``allocations`` settle those invoices now and the rest stays an unapplied credit.
    ``return_links`` name the returned lines, the quantities and the part of the credit each
    accounts for; one link without a part counts the whole credit. Linking is a record only and
    moves no stock (D06-14)."""
    money = _money(amount)
    links = _credit_links(return_links, money)
    cleaned, reference_key = _reference(reference)
    if basis not in {name for name, _ in CREDIT_BASES}:
        raise _invalid("Choose what the credit is for.", "basis")
    proof = _evidence(evidence)
    _not_future(credit_date, ctx.at, "credit_date")
    payload = {
        "supplier": uuid.UUID(str(supplier_id)),
        "reference": cleaned,
        "credit_date": credit_date,
        "amount": money,
        "basis": basis,
        "evidence": proof,
        "allocations": [(uuid.UUID(str(o)), part) for o, part in allocations],
        "return_links": [(line, str(q), part) for line, q, part in links],
        "posting_date": posting_date,
    }

    def body(posting: Posting) -> Mapping[str, Any]:
        supplier = Supplier.objects.select_for_update(no_key=True).filter(pk=supplier_id).first()
        if supplier is None:
            raise _invalid("Choose one of the listed suppliers.", "supplier")
        refuse_before_opening(supplier, credit_date, "credit_date")
        taken = credit_reference_taken(supplier, reference_key)
        if taken is not None:
            raise ClinicError(
                ErrorCode.INVALID_VALUE,
                f"This supplier's credit {cleaned} is already recorded as {taken.number}.",
                field_errors={"reference": ["Already recorded."]},
                suggested_next_action="Open the recorded credit instead of entering it twice.",
            )
        targets = _targets(supplier, allocations)
        document = posting.open_document(
            SUPPLIER_CREDIT,
            source_kind=SUPPLIER_CREDIT.code,
            source_id=uuid.uuid4(),
            source_date=credit_date,
            posting_date=posting_date,
            reason=f"Credit {cleaned} from {supplier.name}",
        )
        payable = control_account("supplier_payable")
        purchases = control_account("purchases_control")
        ledger.post_journal(
            posting,
            document,
            purpose="supplier_credit",
            entries=[
                Entry(payable, debit=money, counterparty_kind=SUPPLIER,
                      counterparty_id=supplier.pk),
                Entry(purchases, credit=money, counterparty_kind=SUPPLIER,
                      counterparty_id=supplier.pk),
            ],
        )  # fmt: skip
        settlement = ledger.open_settlement(
            posting,
            document,
            kind="supplier_credit",
            counterparty_kind=SUPPLIER,
            counterparty_id=supplier.pk,
            amount=money,
        )
        if targets:
            ledger.lock_allocation_plan([(settlement, [o for o, _ in targets])])
            ledger.allocate(posting, document, settlement, targets)
        recorded = SupplierCredit.objects.create(
            document=document,
            supplier=supplier,
            settlement=settlement,
            basis=basis,
            reference=cleaned,
            reference_key=reference_key,
            credit_date=credit_date,
            amount_minor=money.minor,
            currency_code=money.currency.code,
            evidence=proof,
        )
        for return_line_id, quantity, part in links:
            line = supplier_returns.return_line_named(return_line_id)
            if line.supplier_return.supplier_id != supplier.pk:
                raise _invalid("Choose a line returned to this supplier.", "return_links")
            supplier_returns.add_link(
                posting, document, line, kind="credit", quantity=quantity, credit=recorded,
                value=part,
            )  # fmt: skip
        posting.checkpoint("after_credit")
        applied = sum(part.minor for _, part in targets)
        return {
            "credit": document.number,
            "amount_minor": str(money.minor),
            "applied_minor": str(applied),
            "unapplied_minor": str(money.minor - applied),
            "stock_effect": "none",
            "cash_effect": "none",
        }

    return run_command(
        ctx,
        operation="finance.supplier_credit.post",
        key=key,
        payload=payload,
        capabilities=(CREDIT_POST,),
        classification="finance",
        body=body,
    )


# --- opening balances -------------------------------------------------------------------------


def start_opening(
    authority: Authority,
    *,
    supplier: Supplier,
    kind: str,
    basis: str,
    cutoff_date: date,
    amount: Money,
    evidence: str,
    reference: str = "",
    item_date: date | None = None,
    due_date: date | None = None,
) -> SupplierOpening:
    """Enter one opening balance as a draft (PROPOSED evidence); another person posts it."""
    if kind not in {name for name, _ in OPENING_KINDS}:
        raise _invalid("Choose a payable, an advance or a credit.", "kind")
    if basis not in {name for name, _ in OPENING_BASES}:
        raise _invalid("Choose an aggregate balance or one open item.", "basis")
    authority.require(OPENING_CAPABILITY[kind])
    money = _money(amount)
    proof = _evidence(evidence)
    _not_future(cutoff_date, authority.at, "cutoff_date")
    cleaned, reference_key = "", ""
    if reference.strip() or basis == "detailed":
        cleaned, reference_key = _reference(reference)
    if item_date is not None and item_date > cutoff_date:
        raise _invalid("An open item is dated on or before the cutoff.", "item_date")
    if due_date is not None and kind != "payable":
        raise _invalid("Only a payable has a due date.", "due_date")
    return SupplierOpening.objects.create(
        supplier=supplier,
        kind=kind,
        basis=basis,
        cutoff_date=cutoff_date,
        reference=cleaned,
        reference_key=reference_key,
        item_date=item_date,
        due_date=due_date,
        amount_minor=money.minor,
        currency_code=money.currency.code,
        evidence=proof,
        created_by=_actor(authority),
        created_at=authority.at,
        updated_at=authority.at,
    )


def abandon_opening(
    authority: Authority, opening_id: uuid.UUID | str, version: int, *, reason: str
) -> SupplierOpening:
    """Abandon an opening draft, by the person who entered it.

    A draft that a trial import created is abandoned only through that import's own withdraw
    or abandon, which sets the same marker its posting sets: abandoning it here would leave an
    approved batch unpostable (the module that created it refuses it otherwise,
    ``operations.cutoffs.require_own_path``; G10-20 (d), D06-31)."""
    with transaction.atomic():
        opening = drafts.lock_draft(SupplierOpening, opening_id, version)
        authority.require(OPENING_CAPABILITY[opening.kind])
        cutoffs.require_own_path("supplier_opening", opening.pk)
        if opening.created_by_id != _actor(authority).pk:
            raise ClinicError(
                ErrorCode.FORBIDDEN, "Only the person who entered this opening abandons it."
            )
        drafts.abandon(opening, at=authority.at, reason=reason)
        return opening


def standing_openings(supplier: Supplier) -> QuerySet[SupplierOpening]:
    return SupplierOpening.objects.filter(supplier=supplier, status="posted").exclude(
        posted_document_id__in=PostedDocument.objects.filter(reversal_of__isnull=False).values(
            "reversal_of_id"
        )
    )


def _refuse_overlap(opening: SupplierOpening) -> None:
    """One cutoff per supplier; per kind one aggregate or detailed items, never both; a
    detailed payable's reference is not a standing invoice's or another item's (D06-08); and
    nothing recorded here is dated on or before the cutoff (G06-01)."""
    standing = standing_openings(opening.supplier)
    other_cutoff = standing.exclude(cutoff_date=opening.cutoff_date).first()
    if other_cutoff is not None:
        raise _invalid(
            f"This supplier's openings are at {other_cutoff.cutoff_date}; use that cutoff.",
            "cutoff_date",
        )
    same_kind = standing.filter(kind=opening.kind)
    if opening.basis == "aggregate" and same_kind.exists():
        raise _invalid(
            "This supplier already has an opening of this kind; an aggregate balance would "
            "count it twice.",
            "basis",
        )
    if opening.basis == "detailed" and same_kind.filter(basis="aggregate").exists():
        raise _invalid("This supplier's aggregate opening already covers its open items.", "basis")
    if opening.basis == "detailed" and opening.kind == "payable":
        taken = posted_reference(opening.supplier, opening.reference_key)
        if taken is not None:
            raise _invalid(f"This reference is already owed as {taken.number}.", "reference")
    recorded = _recorded_through(opening.supplier, opening.cutoff_date)
    if recorded is not None:
        raise _invalid(
            f"{recorded.number} is already recorded here on or before the cutoff; an opening "
            "balance at that cutoff would count it twice. Use a cutoff before the first "
            "document recorded here.",
            "cutoff_date",
        )


def _recorded_through(supplier: Supplier, cutoff: date) -> PostedDocument | None:
    """A standing supplier invoice, credit, payment or refund recorded here and dated on or
    before ``cutoff`` (review R12, root gate G06-01): an opening at that cutoff, aggregate or
    detailed, already contains it."""
    gone = PostedDocument.objects.filter(reversal_of__isnull=False).values("reversal_of_id")
    candidates = [
        SupplierInvoice.objects.filter(supplier=supplier, status="posted",
                                       invoice_date__lte=cutoff).values("posted_document_id"),
        SupplierCredit.objects.filter(supplier=supplier, credit_date__lte=cutoff)
        .values("document_id"),
        Payment.objects.filter(settlement__counterparty_kind=SUPPLIER,
                               settlement__counterparty_id=supplier.pk, paid_date__lte=cutoff)
        .values("document_id"),
        SupplierRefund.objects.filter(supplier=supplier, received_date__lte=cutoff)
        .values("document_id"),
    ]  # fmt: skip
    for ids in candidates:
        found = PostedDocument.objects.filter(pk__in=ids).exclude(pk__in=gone).first()
        if found is not None:
            return found
    return None


def post_opening(
    ctx: CommandContext,
    *,
    key: object,
    opening_id: uuid.UUID | str,
    version: int,
    posting_date: date | None = None,
) -> Outcome:
    """Post an opening balance entered by someone else, once (D06-08).

    A draft that a trial import created (S10's supplier rows) is posted only by that import's
    own posting, after its control-sheet approval: the module that created it refuses it here
    otherwise (``operations.cutoffs.require_own_path``; G10-16, D06-30)."""
    found = SupplierOpening.objects.filter(pk=opening_id).first()
    if found is None:
        raise ClinicError(ErrorCode.FORBIDDEN, "You cannot perform or view this.")
    capability = OPENING_CAPABILITY[found.kind]
    payload = {
        "opening": uuid.UUID(str(opening_id)),
        "version": version,
        "posting_date": posting_date,
    }

    def body(posting: Posting) -> Mapping[str, Any]:
        opening = drafts.lock_draft(SupplierOpening, opening_id, version)
        cutoffs.require_own_path("supplier_opening", opening.pk)
        if opening.created_by_id == ctx.actor.pk:
            raise ClinicError(
                ErrorCode.FORBIDDEN,
                "A second person checks and posts an opening balance.",
                suggested_next_action="Ask a colleague who holds the same permission.",
            )
        supplier = Supplier.objects.select_for_update(no_key=True).get(pk=opening.supplier_id)
        _refuse_overlap(opening)
        label = dict(OPENING_KINDS)[opening.kind]
        document = posting.open_document(
            SUPPLIER_OPENING,
            source_kind=SUPPLIER_OPENING.code,
            source_id=opening.pk,
            source_date=opening.cutoff_date,
            posting_date=posting_date,
            created_by=opening.created_by,
            reason=f"{label.capitalize()} of {supplier.name} at {opening.cutoff_date}",
        )
        money = Money(opening.amount_minor, ledger.ledger_currency())
        control = control_account("opening_control")
        if opening.kind == "payable":
            opening.obligation = ledger.recognize_obligation(
                posting, document, kind="opening", counterparty_kind=SUPPLIER,
                counterparty_id=supplier.pk, amount=money, due_date=opening.due_date,
            )  # fmt: skip
            entries = [
                _supplier_entry(control, supplier, debit=money),
                _supplier_entry(control_account("supplier_payable"), supplier, credit=money,
                                obligation=opening.obligation),
            ]  # fmt: skip
        else:
            opening.settlement = ledger.open_settlement(
                posting, document, kind="opening", counterparty_kind=SUPPLIER,
                counterparty_id=supplier.pk, amount=money,
            )  # fmt: skip
            side = "supplier_advance" if opening.kind == "advance" else "supplier_payable"
            entries = [
                _supplier_entry(control_account(side), supplier, debit=money),
                _supplier_entry(control, supplier, credit=money),
            ]
        ledger.post_journal(posting, document, purpose="supplier_opening", entries=entries)
        opening.reviewed_by = ctx.actor
        opening.reviewed_at = ctx.at
        opening.status = "posted"
        opening.posted_document = document
        drafts.save_edit(
            opening,
            at=ctx.at,
            fields=[
                "status", "posted_document", "obligation", "settlement", "reviewed_by",
                "reviewed_at",
            ],
        )  # fmt: skip
        posting.checkpoint("after_opening")
        return {
            "opening": document.number,
            "kind": opening.kind,
            "amount_minor": str(money.minor),
            "evidence_status": "PROPOSED",
            "stock_effect": "none",
            "cash_effect": "none",
        }

    return run_command(
        ctx,
        operation="finance.supplier_opening.post",
        key=key,
        payload=payload,
        capabilities=(capability,),
        classification="finance",
        body=body,
    )


# --- payments, applications and refunds -------------------------------------------------------


def settlement_kind(settlement: Settlement) -> str | None:
    """``advance`` or ``credit``: what an unapplied part of a supplier settlement is (a
    payment's remainder is an advance; an opening is what it was entered as)."""
    if settlement.counterparty_kind != SUPPLIER:
        return None
    if settlement.kind == "payment":
        return "advance"
    if settlement.kind == "supplier_credit":
        return "credit"
    if settlement.kind == "opening":
        opening = SupplierOpening.objects.filter(settlement=settlement).first()
        if opening is not None and opening.kind in ("advance", "credit"):
            return opening.kind
    return None


def settlement_of(document_id: uuid.UUID | str) -> Settlement:
    """The settlement a payment, credit or opening document opened."""
    found: Settlement = Settlement.objects.get(document_id=uuid.UUID(str(document_id)))
    return found


def unapplied(settlement: Settlement) -> int:
    return settlement.amount_minor - ledger.allocated_from(settlement)


def unapplied_settlements(supplier: Supplier) -> list[tuple[Settlement, str, int]]:
    """The supplier's standing advances and credits with an unapplied amount, oldest first."""
    rows = live(
        Settlement.objects.filter(
            counterparty_kind=SUPPLIER,
            counterparty_id=supplier.pk,
            kind__in=("payment", "supplier_credit", "opening"),
        )
    ).order_by("document__posted_at", "document__number")
    found = []
    for settlement in rows:
        kind = settlement_kind(settlement)
        free = unapplied(settlement)
        if kind is not None and free > 0:
            found.append((settlement, kind, free))
    return found


def _supplier_cash(cash_account_id: uuid.UUID | str) -> CashAccount:
    found = (
        CashAccount.objects.select_related("account")
        .filter(pk=cash_account_id, account__is_active=True)
        .first()
    )
    if found is None:
        raise _invalid("Choose one of the listed cash accounts.", "cash_account")
    if found.pays_salaries:
        # D06-09 (provisional, owner question): supplier money does not pass through an
        # account whose history is restricted, so supplier statements never need cash.full.
        raise _invalid(
            "Supplier money is not paid from or into a salary-paying account here.",
            "cash_account",
        )
    return found


def _business_date(value: date | None, ctx: CommandContext, field_name: str) -> date:
    chosen = value or ctx.business_date
    if chosen > ctx.business_date:
        raise _invalid("This date cannot be in the future.", field_name)
    return chosen


def pay_supplier(
    ctx: CommandContext,
    *,
    key: object,
    supplier_id: uuid.UUID | str,
    cash_account_id: uuid.UUID | str,
    amount: Money,
    allocations: Sequence[tuple[uuid.UUID | str, Money]] = (),
    advance: bool = False,
    paid_date: date | None = None,
    posting_date: date | None = None,
    reference: str = "",
) -> Outcome:
    """Pay a supplier from a cash account (UI-50/UI-51) through S07's :func:`cash.pay_out`.

    The allocations settle those invoices or payable openings; a remainder is an advance only
    when ``advance`` says so explicitly (never inferred), and an advance without a remainder is
    refused so the flag cannot be misread."""
    money = _money(amount)
    cash_account = _supplier_cash(cash_account_id)
    paid = _business_date(paid_date, ctx, "paid_date")
    allocated = sum(_money(part, "allocations").minor for _, part in allocations)
    if allocated > money.minor:
        raise _invalid("The allocations add up to more than the payment.", "allocations")
    remainder = money.minor - allocated
    if remainder and not advance:
        raise ClinicError(
            ErrorCode.INVALID_VALUE,
            f"{remainder} of this payment is not allocated to an invoice.",
            field_errors={"advance": ["Allocate it, or record the remainder as an advance."]},
            suggested_next_action="Allocate it, or tick 'record the remainder as an advance'.",
        )
    if advance and not remainder:
        raise _invalid("Nothing is left over to record as an advance.", "advance")
    payload = {
        "supplier": uuid.UUID(str(supplier_id)),
        "cash_account": cash_account.pk,
        "amount": money,
        "allocations": [(uuid.UUID(str(o)), part) for o, part in allocations],
        "advance": advance,
        "paid_date": paid_date,
        "posting_date": posting_date,
        "reference": _clean(reference, 64, "reference"),
    }

    def body(posting: Posting) -> Mapping[str, Any]:
        supplier = Supplier.objects.select_for_update(no_key=True).filter(pk=supplier_id).first()
        if supplier is None:
            raise _invalid("Choose one of the listed suppliers.", "supplier")
        refuse_before_opening(supplier, paid, "paid_date")
        targets = _targets(supplier, allocations)
        document = posting.open_document(
            SUPPLIER_PAYMENT,
            source_kind=SUPPLIER_PAYMENT.code,
            source_id=uuid.uuid4(),
            source_date=paid,
            posting_date=posting_date,
            reason=f"Payment to {supplier.name}",
        )
        payable = control_account("supplier_payable")
        prepaid = control_account("supplier_advance") if remainder else None
        cash.lock_accounts([cash_account.account, payable, *([prepaid] if prepaid else [])])
        payment = cash.pay_out(
            posting,
            document,
            cash=cash_account,
            purpose="supplier",
            counterparty_kind=SUPPLIER,
            counterparty_id=supplier.pk,
            amount=money,
            payable=payable,
            allocations=targets,
            paid_date=paid,
            reference=reference,
            advance=prepaid,
        )
        posting.checkpoint("after_supplier_payment")
        return {
            "payment": document.number,
            "payment_id": str(payment.pk),
            "allocated_minor": str(allocated),
            "advance_minor": str(remainder),
        }

    return run_command(
        ctx,
        operation="finance.supplier_payment.post",
        key=key,
        payload=payload,
        capabilities=(MONEY_PAY,),
        classification="finance",
        body=body,
    )


def _source(settlement_id: uuid.UUID | str) -> tuple[Settlement, str, Supplier]:
    settlement = Settlement.objects.filter(pk=settlement_id, counterparty_kind=SUPPLIER).first()
    kind = settlement_kind(settlement) if settlement is not None else None
    if settlement is None or kind is None:
        raise _invalid("Choose one of the supplier's unapplied credits or advances.", "settlement")
    return settlement, kind, supplier_named(settlement.counterparty_id)


def apply_unapplied(
    ctx: CommandContext,
    *,
    key: object,
    settlement_id: uuid.UUID | str,
    allocations: Sequence[tuple[uuid.UUID | str, Money]],
    posting_date: date | None = None,
) -> Outcome:
    """Apply an unapplied advance or credit to the supplier's open invoices (UI-51). An
    advance moves from supplier advance to supplier payable; a credit already reduced the
    payable when it was recognized, so applying it has no journal."""
    settlement, kind, supplier = _source(settlement_id)
    if not allocations:
        raise _invalid("Choose at least one invoice to apply it to.", "allocations")
    for _, part in allocations:
        _money(part, "allocations")
    doc_type = ADVANCE_APPLICATION if kind == "advance" else CREDIT_APPLICATION
    payload = {
        "settlement": settlement.pk,
        "allocations": [(uuid.UUID(str(o)), part) for o, part in allocations],
        "posting_date": posting_date,
    }

    def body(posting: Posting) -> Mapping[str, Any]:
        targets = _targets(supplier, allocations)
        total = Money(sum(part.minor for _, part in targets), ledger.ledger_currency())
        document = posting.open_document(
            doc_type,
            source_kind=doc_type.code,
            source_id=uuid.uuid4(),
            source_date=ctx.business_date,
            posting_date=posting_date,
            reason=f"{kind.capitalize()} applied for {supplier.name}",
        )
        payable = control_account("supplier_payable")
        prepaid = control_account("supplier_advance")
        if kind == "advance":
            cash.lock_accounts([payable, prepaid])
        ledger.lock_allocation_plan([(settlement, [o for o, _ in targets])])
        if kind == "advance":
            ledger.post_journal(
                posting,
                document,
                purpose="advance_application",
                entries=[
                    _supplier_entry(payable, supplier, debit=total),
                    _supplier_entry(prepaid, supplier, credit=total),
                ],
            )
        ledger.allocate(posting, document, settlement, targets)
        SettlementApplication.objects.create(
            document=document,
            supplier=supplier,
            settlement=settlement,
            kind=kind,
            amount_minor=total.minor,
            currency_code=total.currency.code,
        )
        posting.checkpoint("after_application")
        return {"application": document.number, "kind": kind, "amount_minor": str(total.minor)}

    return run_command(
        ctx,
        operation=f"finance.supplier_{kind}.apply",
        key=key,
        payload=payload,
        capabilities=(MONEY_PAY if kind == "advance" else CREDIT_POST,),
        classification="finance",
        body=body,
    )


def receive_refund(
    ctx: CommandContext,
    *,
    key: object,
    settlement_id: uuid.UUID | str,
    cash_account_id: uuid.UUID | str,
    amount: Money,
    evidence: str,
    received_date: date | None = None,
    posting_date: date | None = None,
    reference: str = "",
) -> Outcome:
    """Record money a supplier paid back against an unapplied advance or credit (UI-35/UI-50):
    cash debited; supplier advance (or payable, for a credit) credited; the unapplied amount
    falls by the refund. Never more than is unapplied."""
    settlement, kind, supplier = _source(settlement_id)
    money = _money(amount)
    cash_account = _supplier_cash(cash_account_id)
    received = _business_date(received_date, ctx, "received_date")
    proof = _evidence(evidence)
    cleaned = _clean(reference, 64, "reference")
    payload = {
        "settlement": settlement.pk,
        "cash_account": cash_account.pk,
        "amount": money,
        "evidence": proof,
        "received_date": received_date,
        "posting_date": posting_date,
        "reference": cleaned,
    }

    def body(posting: Posting) -> Mapping[str, Any]:
        Supplier.objects.select_for_update(no_key=True).get(pk=supplier.pk)
        refuse_before_opening(supplier, received, "received_date")
        document = posting.open_document(
            SUPPLIER_REFUND,
            source_kind=SUPPLIER_REFUND.code,
            source_id=uuid.uuid4(),
            source_date=received,
            posting_date=posting_date,
            reason=f"Refund from {supplier.name}",
        )
        side = control_account("supplier_advance" if kind == "advance" else "supplier_payable")
        cash.lock_accounts([cash_account.account, side])
        # The cash account's opening (S10) already holds money received by its cutoff (G10-20).
        cash.refuse_before_opening(
            cash_account, document.posting_date, received, field="received_date"
        )
        ledger.lock_allocation_plan([(settlement, [])])
        obligation = ledger.recognize_obligation(
            posting, document, kind="supplier_refund", counterparty_kind=SUPPLIER,
            counterparty_id=supplier.pk, amount=money,
        )  # fmt: skip
        ledger.post_journal(
            posting,
            document,
            purpose="supplier_refund",
            entries=[
                Entry(cash_account.account, debit=money),
                _supplier_entry(side, supplier, credit=money, obligation=obligation),
            ],
        )
        ledger.allocate(posting, document, settlement, [(obligation, money)])
        SupplierRefund.objects.create(
            document=document,
            supplier=supplier,
            settlement=settlement,
            obligation=obligation,
            cash_account=cash_account,
            kind=kind,
            amount_minor=money.minor,
            currency_code=money.currency.code,
            received_date=received,
            reference=cleaned,
            evidence=proof,
        )
        posting.checkpoint("after_refund")
        return {"refund": document.number, "kind": kind, "amount_minor": str(money.minor)}

    return run_command(
        ctx,
        operation="finance.supplier_refund.post",
        key=key,
        payload=payload,
        capabilities=(MONEY_RECEIVE,),
        classification="finance",
        body=body,
    )
