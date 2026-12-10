"""S08 pay accruals: the maker's drafts and their approval, which posts (T11).

Journals (data model, "Monetary engine"), all under restricted documents on restricted accounts:

======================================  =========================  =========================
Document                                Debit                      Credit
======================================  =========================  =========================
Pay accrual (approval of version 1)     payroll expense            payroll payable
Pay correction, increase                payroll expense            payroll payable
Pay correction, reduction               payroll payable            payroll expense
Pay payment (``payments``)              payroll payable            salary-paying cash account
======================================  =========================  =========================

The accrual owns the expense; a payment only settles the payable, so accruing 300 and paying 200
leaves 100 due and 300 of expense, never 500 (T11). Every posting runs through
:func:`clinic.operations.kernel.run_command` and writes money only through
:mod:`clinic.finance.ledger`.

Maker and approver are different people (the draft's creator never approves it, and only its
creator edits it), and nobody prepares, approves or pays their own pay record (D08-08). The
approval refuses a draft that changed since the approver looked at it (its version).

Locks, in the S02 global order (D02-08) as D08-17 states it: the draft row first
(``lock_draft``), then the original accrual of a correction's chain (``FOR NO KEY UPDATE``, the
chain lock), then the posted documents of every version of that chain ``FOR KEY SHARE`` in id
order (``lock_version_documents``, D08-19), then the new document (period row and number
counter), then the payroll accounts in one sorted batch, then settlements and obligations (the
ledger). An original's approval has no chain yet, so it skips the chain and version-document
steps. Starting a draft (``start_accrual``, ``start_correction``) first locks the staff record row
``FOR NO KEY UPDATE``, which orders two makers of one record (G08-27 races), and checks the pay
opening cutoff early, right after that lock and before any payroll account; approval, a
correction and a payment check it again under the payroll payable lock, the lock S10 posts a pay
opening under, so an opening posted meanwhile is waited for and then seen (D08-25, PE-01).
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any, Final

from django.db import IntegrityError, connection, transaction
from django.db.models import Q, QuerySet, Sum

from clinic.finance import cash, ledger
from clinic.finance.ledger import Entry
from clinic.finance.models import Account, Allocation, Obligation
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
from clinic.people import access
from clinic.people.models import Employee, PayAccrual, PayComponent, PayPeriod
from clinic.people.staff import actor, audit, clean, invalid
from clinic.shared.errors import ClinicError, ErrorCode
from clinic.shared.money import Money

# D08-04: the rules this code applies to an approval, recorded on every posted version.
POLICY_VERSION: Final = "S08-PROPOSED-2026-11-04"
# What the screens show for that version: a plain label, never the internal identifier (G08-14).
POLICY_LABEL: Final = "Proposed policy, 2026-11-04"

PAY_ACCRUAL: Final = register_document_type(
    DocumentType("people.pay_accrual", "PAC", "restricted", "payroll.approve", label="Pay accrual")
)
PAY_CORRECTION: Final = register_document_type(
    DocumentType(
        "people.pay_correction", "PCO", "restricted", "payroll.approve", label="Pay correction"
    )
)
EMPLOYEE: Final = "employee"
APPROVE_OPERATION: Final = "people.pay_accrual.approve"


# --- accounts ---------------------------------------------------------------------------------


def payroll_account(category: str) -> Account:
    """The one active restricted account of a payroll category; anything else is a
    configuration error, never a guess (as S07's ``control_account``, D07-05)."""
    found = list(Account.objects.filter(category=category, is_active=True, restricted=True)[:2])
    if len(found) != 1:
        raise invalid(
            f"The {category.replace('_', ' ')} account is not configured; nothing was posted.",
            next_action="Ask the maintainer to configure exactly one restricted account.",
        )
    return found[0]


def configure_payroll_accounts(authority: Authority) -> dict[str, Account]:
    """Create the restricted payroll expense and payable accounts if they do not exist
    (configuration: ``clinic.configure``; nothing is posted)."""
    authority.require("clinic.configure")
    made = {}
    with transaction.atomic():
        for category, name in (
            ("payroll_expense", "Payroll expense"),
            ("payroll_payable", "Payroll payable"),
        ):
            existing = Account.objects.filter(category=category, restricted=True).first()
            made[category] = existing or ledger.create_account(
                authority, code=category.upper(), name=name, category=category, restricted=True
            )
    return made


# --- reading ----------------------------------------------------------------------------------


def _money(minor: int) -> Money:
    return Money(minor, ledger.ledger_currency())


def is_reversed(document_id: uuid.UUID | None) -> bool:
    return (
        document_id is not None
        and PostedDocument.objects.filter(reversal_of_id=document_id).exists()
    )


def originals() -> QuerySet[PayAccrual]:
    return PayAccrual.objects.filter(corrects__isnull=True)


def versions(original: PayAccrual) -> list[PayAccrual]:
    """The posted versions of an accrual, oldest first (version 1 is the original)."""
    return list(
        PayAccrual.objects.filter(Q(pk=original.pk) | Q(corrects=original), status="posted")
        .select_related("posted_document")
        .order_by("version_no")
    )


def standing_versions(original: PayAccrual) -> list[PayAccrual]:
    """Posted versions whose document was not reversed. Only the latest can be reversed while
    later ones stand (each version depends on the one it replaces), so these are a prefix."""
    return [v for v in versions(original) if not is_reversed(v.posted_document_id)]


def lock_version_documents(originals_: Sequence[PayAccrual]) -> None:
    """The posted documents of every version of ``originals_``, ``FOR KEY SHARE`` in id order
    (D08-17, D08-19, gate G08-05 and G08-06). Taken right after the chain lock, before anything
    reads what stands or locks an account: a reversal holds the document it reverses ``FOR
    UPDATE`` from its first statement, so a correction or payment waits here for a reversal in
    flight and then reads it, and a later reversal waits for the correction or payment and then
    finds what relies on the version. Waiting here, before the accounts, also keeps the reversal's
    order (document, then accounts), so the two never deadlock. A dependency row does not do
    this: its foreign key is checked only at commit."""
    ids = sorted(
        str(ident)
        for ident in PayAccrual.objects.filter(
            Q(pk__in=[o.pk for o in originals_]) | Q(corrects__in=[o.pk for o in originals_]),
            status="posted",
        ).values_list("posted_document_id", flat=True)
        if ident is not None
    )
    if ids:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT id FROM clinic_operations_posteddocument WHERE id = ANY(%s::uuid[]) "
                "ORDER BY id FOR KEY SHARE",
                [ids],
            )


def chain_obligations(original: PayAccrual) -> list[Obligation]:
    ids = [v.obligation_id for v in standing_versions(original) if v.obligation_id is not None]
    return list(Obligation.objects.filter(pk__in=ids).order_by("id"))


@dataclass(frozen=True, slots=True)
class Figures:
    """An accrual's approved net, what was paid against it and what is still due, in minor units.

    ``approved`` is the net of its latest standing version (zero once the original is reversed);
    ``paid`` is the payment allocations to its obligations, releases included; ``due`` is
    approved minus paid. ``reduced`` is what corrections took off, by allocation (so the
    obligations less every allocation equal ``due`` as well).
    """

    approved: int
    paid: int
    reduced: int
    standing: bool = True

    @property
    def due(self) -> int:
        return self.approved - self.paid

    @property
    def state(self) -> str:
        if not self.standing:
            return "reversed"
        if self.approved == 0:
            return "nothing due"
        if self.paid == 0:
            return "unpaid"
        return "paid" if self.due == 0 else "partly paid"


def _allocated(obligations: Sequence[Obligation], *, kind: str) -> int:
    total = Allocation.objects.filter(
        obligation__in=list(obligations), settlement__kind=kind
    ).aggregate(s=Sum("amount_minor"))["s"]
    return int(total or 0)


def figures(original: PayAccrual) -> Figures:
    standing = standing_versions(original)
    approved = (standing[-1].net_minor or 0) if standing else 0
    obligations = chain_obligations(original)
    return Figures(
        approved=approved,
        paid=_allocated(obligations, kind="payment"),
        reduced=_allocated(obligations, kind="pay_reduction"),
        standing=bool(standing),
    )


def accrual(authority: Authority, accrual_id: uuid.UUID | str) -> PayAccrual:
    """Any version, for a ``payroll.read`` holder; a missing one answers like a hidden one."""
    access.require(authority)
    found = (
        PayAccrual.objects.select_related("employee", "period", "posted_document", "created_by")
        .filter(pk=accrual_id)
        .first()
    )
    if found is None:
        raise access.not_found()
    return found


# --- the maker's drafts -----------------------------------------------------------------------


def _amount(value: object, field: str, *, allow_zero: bool = False) -> int:
    if not isinstance(value, Money):
        raise invalid("Enter an amount.", field)
    minor = ledger.require_ledger_money(value, ledger.ledger_currency())
    if minor < 0 or (minor == 0 and not allow_zero):
        raise invalid("Enter an amount above zero.", field)
    return minor


def _not_own(authority: Authority, employee: Employee, what: str) -> None:
    """D08-08: nobody prepares, approves or pays their own pay record."""
    if employee.person_id is not None and employee.person_id == actor(authority).pk:
        raise ClinicError(
            ErrorCode.FORBIDDEN,
            f"You cannot {what} your own pay record.",
            suggested_next_action="Ask another holder of the permission.",
        )


def holding_slots() -> QuerySet[PayAccrual]:
    """Originals that hold their source and period: drafts, and postings not reversed. An
    abandoned draft or a fully reversed original frees both (D08-07, gate G08-01)."""
    return (
        originals()
        .exclude(status="abandoned")
        .exclude(status="posted", posted_document__reversed_by__isnull=False)
    )


def _source_taken() -> ClinicError:
    return invalid(
        "This source is already accrued in a standing accrual; correct that accrual, or reverse "
        "it first if it was wrong.",
        "source_reference",
    )


def _period_taken() -> ClinicError:
    return invalid(
        "This period already has a standing accrual of this type; correct it, or reverse it "
        "first if it was wrong.",
        "period",
    )


def start_accrual(
    authority: Authority,
    *,
    period_id: uuid.UUID | str,
    base: Money,
    source_reference: str,
    due_date: date | None = None,
    accrual_type: str = "regular",
) -> PayAccrual:
    """A draft accrual (version 1) for one period: the agreed base amount and the reference of
    its source, such as the approved pay sheet line. Nothing is posted."""
    access.require(authority, access.WRITE)
    minor = _amount(base, "base", allow_zero=True)
    reference = clean(source_reference, 64, "source_reference")
    if not reference:
        raise invalid("Enter the source reference (for example the pay sheet line).", "source")
    with transaction.atomic():
        period = PayPeriod.objects.select_related("employee").filter(pk=period_id).first()
        if period is None:
            raise access.not_found()
        Employee.objects.select_for_update(no_key=True).get(pk=period.employee_id)
        _not_own(authority, period.employee, "prepare")
        # Early: a period starting on or before a standing pay opening's cutoff is already in
        # it (G10-20); the approval asks again under the payroll payable lock.
        cutoffs.refuse_on_or_before("employee", period.employee_id, [period.start], field="period")
        key = reference.casefold()
        standing = holding_slots()
        if standing.filter(source_key=key).exists():
            raise _source_taken()
        if standing.filter(period=period, accrual_type=accrual_type).exists():
            raise _period_taken()
        try:
            with transaction.atomic():
                draft = PayAccrual.objects.create(
                    employee=period.employee,
                    period=period,
                    accrual_type=accrual_type,
                    base_minor=minor,
                    currency_code=ledger.ledger_currency().code,
                    source_reference=reference,
                    source_key=key,
                    due_date=due_date,
                    created_by=actor(authority),
                    created_at=authority.at,
                    updated_at=authority.at,
                )
        except IntegrityError as error:
            # Another draft of this source or period was committed meanwhile (migration 0010).
            if "one standing pay accrual" not in str(error):
                raise
            raise invalid(
                "Another accrual for this source or period was prepared meanwhile; reload and "
                "check the list."
            ) from None
        audit(authority, "people.pay_accrual.draft", {"accrual": str(draft.pk)})
    return draft


def start_correction(
    authority: Authority, *, accrual_id: uuid.UUID | str, base: Money, reason: str
) -> PayAccrual:
    """A draft correction: the next version of a posted accrual, with a new base amount and a
    reason. The current version's components are copied so the maker changes only what is
    wrong. Nothing is posted until it is approved."""
    access.require(authority, access.WRITE)
    minor = _amount(base, "base", allow_zero=True)
    why = clean(reason, 300, "reason")
    if not why:
        raise invalid("Give the reason for the correction.", "reason")
    with transaction.atomic():
        original = originals().select_related("employee").filter(pk=accrual_id).first()
        if original is None:
            raise access.not_found()
        Employee.objects.select_for_update(no_key=True).get(pk=original.employee_id)
        _not_own(authority, original.employee, "prepare")
        standing = standing_versions(original)
        if not standing:
            raise invalid("This accrual is not posted or was reversed; nothing to correct.")
        if original.corrections.filter(status="draft").exists():
            raise invalid("A correction of this accrual is already being prepared.")
        latest = standing[-1]
        draft = PayAccrual.objects.create(
            employee=original.employee,
            period=original.period,
            accrual_type=original.accrual_type,
            base_minor=minor,
            currency_code=original.currency_code,
            due_date=original.due_date,
            reason=why,
            corrects=original,
            previous=latest,
            # After a reversed later version, the next number follows the highest ever posted, so
            # a reversed version keeps its number (unique among posted versions, D08-10).
            version_no=max(v.version_no for v in versions(original)) + 1,
            created_by=actor(authority),
            created_at=authority.at,
            updated_at=authority.at,
        )
        PayComponent.objects.bulk_create(
            [
                PayComponent(
                    accrual=draft,
                    line_no=line.line_no,
                    kind=line.kind,
                    label=line.label,
                    amount_minor=line.amount_minor,
                    reason=line.reason,
                )
                for line in latest.components.order_by("line_no")
            ]
        )
        audit(
            authority,
            "people.pay_correction.draft",
            {"accrual": str(draft.pk), "corrects": str(original.pk)},
        )
    return draft


def _own_draft(authority: Authority, accrual_id: uuid.UUID | str, version: int) -> PayAccrual:
    draft = drafts.lock_draft(PayAccrual, accrual_id, version)
    if draft.created_by_id != actor(authority).pk:
        raise ClinicError(
            ErrorCode.FORBIDDEN,
            "Only the person who prepared this draft changes it.",
            suggested_next_action="Ask them, or prepare your own draft.",
        )
    return draft


def add_component(
    authority: Authority,
    accrual_id: uuid.UUID | str,
    version: int,
    *,
    kind: str,
    amount: Money,
    label: str,
    reason: str,
) -> PayComponent:
    """Add a manual line to the maker's draft (D08-06). Its reason is required; it is approved
    with the accrual or not at all."""
    access.require(authority, access.WRITE)
    if kind not in {"addition", "reduction"}:
        raise invalid("Choose an addition or a reduction.", "kind")
    minor = _amount(amount, "amount")
    name, why = clean(label, 80, "label"), clean(reason, 300, "reason")
    if not name or not why:
        raise invalid("Give the line a label and a reason.", "reason" if name else "label")
    with transaction.atomic():
        draft = _own_draft(authority, accrual_id, version)
        last = draft.components.order_by("-line_no").values_list("line_no", flat=True).first()
        line = PayComponent.objects.create(
            accrual=draft,
            line_no=(last or 0) + 1,
            kind=kind,
            label=name,
            amount_minor=minor,
            reason=why,
        )
        drafts.save_edit(draft, at=authority.at, fields=[])
    return line


def remove_component(
    authority: Authority, accrual_id: uuid.UUID | str, version: int, *, line_no: int
) -> None:
    access.require(authority, access.WRITE)
    with transaction.atomic():
        draft = _own_draft(authority, accrual_id, version)
        removed, _ = PayComponent.objects.filter(accrual=draft, line_no=line_no).delete()
        if not removed:
            raise invalid("That line is not on this draft.")
        drafts.save_edit(draft, at=authority.at, fields=[])


def abandon(
    authority: Authority, accrual_id: uuid.UUID | str, version: int, *, reason: str
) -> None:
    access.require(authority, access.WRITE)
    with transaction.atomic():
        draft = _own_draft(authority, accrual_id, version)
        drafts.abandon(draft, at=authority.at, reason=reason)
        audit(authority, "people.pay_accrual.abandon", {"accrual": str(draft.pk)})


def net_of(draft: PayAccrual) -> int:
    """Base plus additions less reductions (the database recomputes it at approval)."""
    lines = list(draft.components.all())
    return draft.base_minor + sum(line.signed_minor for line in lines)


# --- approval (posts) -------------------------------------------------------------------------


def approve(
    ctx: CommandContext,
    *,
    key: object,
    accrual_id: uuid.UUID | str,
    version: int,
    posting_date: date | None = None,
) -> Outcome:
    """Approve a draft version (UI-59): post it as a restricted document. Version 1 posts its
    net as payroll expense against payroll payable; a correction posts only its difference to
    the version it replaces (``corrections``). Not a bank action: no money moves."""
    payload = {
        "accrual": uuid.UUID(str(accrual_id)),
        "version": int(version),
        "posting_date": posting_date,
    }

    def body(posting: Posting) -> Mapping[str, Any]:
        draft = drafts.lock_draft(PayAccrual, accrual_id, version)
        approver = ctx.actor
        if draft.created_by_id == approver.pk:
            raise ClinicError(
                ErrorCode.FORBIDDEN,
                "The person who prepared a pay accrual does not approve it.",
                suggested_next_action="Ask another holder of the approval permission.",
            )
        employee = Employee.objects.get(pk=draft.employee_id)
        _not_own(ctx.authority, employee, "approve")
        net = net_of(draft)
        if net < 0:
            raise invalid(
                "The reductions are larger than the base amount; the net cannot be below zero.",
                "components",
            )
        if draft.corrects_id is not None:
            from clinic.people import corrections

            return corrections.post_correction(posting, draft, employee, net, posting_date)
        return _post_original(posting, draft, employee, net, posting_date)

    return run_command(
        ctx,
        operation=APPROVE_OPERATION,
        key=key,
        payload=payload,
        capabilities=(access.APPROVE, access.READ),
        classification="restricted",
        body=body,
        restricted=True,
    )


def open_version_document(
    posting: Posting,
    draft: PayAccrual,
    employee: Employee,
    doc_type: DocumentType,
    posting_date: date | None,
) -> PostedDocument:
    period = draft.period
    return posting.open_document(
        doc_type,
        source_kind=doc_type.code,
        source_id=draft.pk,
        source_date=period.end,
        posting_date=posting_date,
        reason=f"{doc_type.label} {employee.staff_code} {period}",
        created_by=draft.created_by,
    )


def refuse_before_pay_opening(
    draft: PayAccrual, employee: Employee, document: PostedDocument
) -> None:
    """An accrual or correction for a period starting on or before the cutoff of the
    employee's standing pay opening (S10), or posted on or before it, is refused: the opening
    already holds that pay as payable, so accruing it would book its expense and payable twice
    (wave board G10-20, D08-25). Call with the payroll payable account locked, the lock S10
    posts the opening under, so an opening being posted is waited for and then seen."""
    cutoffs.refuse_on_or_before(
        "employee", employee.pk, [draft.period.start, document.posting_date], field="period"
    )


def _post_original(
    posting: Posting,
    draft: PayAccrual,
    employee: Employee,
    net: int,
    posting_date: date | None,
) -> Mapping[str, Any]:
    if net == 0:
        raise invalid("The net is zero; there is nothing to accrue.", "base")
    document = open_version_document(posting, draft, employee, PAY_ACCRUAL, posting_date)
    if document.posting_date < draft.period.start:
        raise invalid("A pay period is accrued once it has started.", "posting_date")
    expense, payable = payroll_account("payroll_expense"), payroll_account("payroll_payable")
    cash.lock_accounts([expense, payable])
    refuse_before_pay_opening(draft, employee, document)
    amount = _money(net)
    obligation = ledger.recognize_obligation(
        posting,
        document,
        kind="pay_accrual",
        counterparty_kind=EMPLOYEE,
        counterparty_id=employee.pk,
        amount=amount,
        due_date=draft.due_date,
        restricted=True,
    )
    ledger.post_journal(
        posting,
        document,
        purpose="pay_accrual",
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
    mark_approved(posting, draft, document, net=net, delta=net, obligation=obligation)
    return {"accrual": document.number}


def mark_approved(
    posting: Posting,
    draft: PayAccrual,
    document: PostedDocument,
    *,
    net: int,
    delta: int,
    obligation: Obligation | None = None,
    reduction: Any = None,
) -> None:
    draft.status = "posted"
    draft.posted_document = document
    draft.net_minor = net
    draft.delta_minor = delta
    draft.policy_version = POLICY_VERSION
    draft.obligation = obligation
    draft.reduction = reduction
    drafts.save_edit(
        draft,
        at=posting.ctx.at,
        fields=[
            "status",
            "posted_document",
            "net_minor",
            "delta_minor",
            "policy_version",
            "obligation",
            "reduction",
        ],
    )
    posting.checkpoint("after_pay_accrual")


def awaiting_approval(authority: Authority) -> list[PayAccrual]:
    access.require(authority)
    return list(
        PayAccrual.objects.filter(status="draft")
        .select_related("employee", "period", "created_by")
        .order_by("created_at", "id")
    )


def recent_corrections(authority: Authority, limit: int = 20) -> list[PayAccrual]:
    """The latest posted corrections, for UI-58 R4 (payroll.read)."""
    access.require(authority)
    return list(
        PayAccrual.objects.filter(status="posted", corrects__isnull=False)
        .select_related("employee", "posted_document")
        .order_by("-posted_document__posted_at", "-posted_document__number")[:limit]
    )
