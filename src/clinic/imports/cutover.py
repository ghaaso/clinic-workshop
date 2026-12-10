"""S10 cutover and the source ledger: from a declared date this application is the one
authoritative record of an item group, every imported row maps to the record it became, and
each batch's reconciliation sheet shows its openings against the approved control sheet.

- ``declare_cutover`` is a kernel command opening one typed cutover document. It needs a posted
  import of the group, no import of the group still open, a date on or after every posted
  cutoff and not in the future, and a declarer who holds the group's approval capabilities and
  staged none of its batches (the designated reviewer, not the preparer; proposed until the
  clinic names who signs, Q-11). After it the group takes no further openings.
- ``source_ledger`` lists every source row identity a person may see: register row to new id.
  Register history rows with no typed document stay source-only and visible here.
- ``reconciliation_sheet`` is a batch's signed sheet plus what was posted: per opening
  document, the amounts and quantities read back from the ledgers, and the opening control
  disclosed (never a plug).

Nothing here posts stock or money: a cutover document has no ledger lines.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Final

from django.db.models import Sum

from clinic.finance.models import JournalLine, SupplierOpening
from clinic.identity.permissions import Authority
from clinic.imports import mapping, openings, staging
from clinic.imports.models import CashOpening, Cutover, SourceIdentity, StagedBatch
from clinic.inventory.models import StockLayer, StockMovement
from clinic.operations.kernel import (
    CommandContext,
    DocumentType,
    Outcome,
    Posting,
    register_document_type,
    run_command,
)
from clinic.shared import clock
from clinic.shared.errors import ClinicError, ErrorCode

GROUP_TARGET: Final = {"stock": "stock", "supplier": "supplier", "cash": "cash", "pay": "pay"}
GROUP_CLASS: Final = {
    "stock": "stock",
    "supplier": "finance",
    "cash": "finance",
    "pay": "restricted",
}
CUTOVER: Final = {
    classification: register_document_type(
        DocumentType(
            f"imports.cutover.{classification}",
            prefix,
            classification,
            None,
            label="Cutover declared",
        )
    )
    for classification, prefix in {"stock": "CUS", "finance": "CUF", "restricted": "CUR"}.items()
}
OPERATION: Final = "imports.cutover.declare"
SOURCE: Final = "imports.cutover"
SOURCES_LIMIT: Final = 300
# Every document type that may put a line on an opening control account (T08 disclosure).
OPENING_DOCUMENT_TYPES: Final = frozenset(
    {
        "finance.supplier_opening",
        openings.CASH_OPENING.code,
        openings.CASH_OPENING_SALARY.code,
        openings.PAY_OPENING.code,
    }
)


def _invalid(message: str, field_name: str | None = None) -> ClinicError:
    return ClinicError(
        ErrorCode.INVALID_VALUE,
        message,
        field_errors={field_name: message} if field_name else {},
    )


def group_capabilities(group: str) -> tuple[str, ...]:
    target = GROUP_TARGET[group]
    return tuple(dict.fromkeys((staging.PREPARE, *openings.TARGET_CAPABILITIES[target])))


def may_see_group(authority: Authority, group: str) -> bool:
    return staging.may_read(authority, StagedBatch(target=GROUP_TARGET[group]))


def declare_cutover(
    ctx: CommandContext,
    *,
    key: object,
    group: str,
    cutover_date: date,
    superseded_sources: str,
) -> Outcome:
    """Declare that from ``cutover_date`` this application holds the one record of ``group``,
    superseding the named sources (for example "SYN stock register, SYN purchase register")."""
    if group not in GROUP_TARGET:
        raise _invalid("Choose stock, supplier balances, cash or pay.", "group")
    sources = " ".join(superseded_sources.split())
    if not sources:
        raise _invalid("Name the registers this application supersedes.", "superseded_sources")
    if len(sources) > SOURCES_LIMIT:
        raise _invalid(f"At most {SOURCES_LIMIT} characters.", "superseded_sources")
    mapping.require_synthetic_text(sources, "list of registers", synthetic=staging.synthetic_only())
    target = GROUP_TARGET[group]
    payload = {"group": group, "date": cutover_date.isoformat(), "sources": sources}

    def body(posting: Posting) -> dict[str, Any]:
        if not may_see_group(ctx.authority, group):
            raise ClinicError(ErrorCode.FORBIDDEN, staging.NOT_VISIBLE)
        # The group's batch rows, locked in id order, serialize two declarers (and a staging
        # or posting of the group); the cutover row is append-only, so it is read, not locked,
        # and its unique group constraint is the backstop.
        batches = list(StagedBatch.objects.select_for_update().filter(target=target).order_by("id"))
        if Cutover.objects.filter(group=group).exists():
            raise ClinicError(ErrorCode.VERSION_CONFLICT, "This group was already cut over.")
        posted = [b for b in batches if b.status == "posted"]
        if not posted:
            raise _invalid("Post an approved opening import of this group first.")
        if any(b.status == "draft" for b in batches):
            # One answer, visible or hidden open batch alike, so a hidden one is not revealed.
            raise _invalid("This group cannot be cut over yet: an import of it is not finished.")
        if any(b.created_by_id == ctx.actor.pk for b in posted):
            raise ClinicError(
                ErrorCode.FORBIDDEN,
                "The person who staged an opening import does not declare its cutover.",
                suggested_next_action="Ask the designated reviewer.",
            )
        latest = max(b.cutoff_date for b in posted)
        if cutover_date < latest:
            raise _invalid(f"The cutover is on or after the last cutoff ({latest}).", "date")
        if cutover_date > clock.local_date():
            raise _invalid("The cutover date cannot be in the future.", "date")
        document = posting.open_document(
            CUTOVER[GROUP_CLASS[group]],
            source_kind=SOURCE,
            source_id=uuid.uuid5(uuid.NAMESPACE_URL, f"clinic-cutover:{group}"),
            source_date=cutover_date,
            created_by=ctx.actor,
            reason=f"Cutover of {group} on {cutover_date}: supersedes {sources}"[:300],
        )
        # No reversal dependency on the openings: a wrong opening is still corrected by its
        # own reversal; the cutover names what it superseded, not a frozen balance.
        Cutover.objects.create(
            group=group,
            cutover_date=cutover_date,
            superseded_sources=sources,
            document=document,
            declared_by=ctx.actor,
            declared_at=ctx.at,
        )
        posting.checkpoint("imports.after_cutover")
        return {
            "group": group,
            "cutover_date": cutover_date.isoformat(),
            "document": document.number,
        }

    return run_command(
        ctx,
        operation=OPERATION,
        key=key,
        payload=payload,
        capabilities=group_capabilities(group),
        classification=GROUP_CLASS[group],
        body=body,
        restricted=group == "pay",
    )


# --- read models ------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class LedgerEntry:
    source_code: str
    source_id: str
    file_sha256: str
    row_number: int
    target_kind: str
    target_label: str
    document: str
    batch_id: uuid.UUID
    batch_name: str


def _visible_identities(authority: Authority) -> Iterable[SourceIdentity]:
    rows = SourceIdentity.objects.select_related("batch", "document").order_by(
        "source_code", "source_id"
    )
    allowed = {
        target
        for target in ("stock", "supplier", "cash", "pay", "history")
        if staging.may_read(authority, StagedBatch(target=target))
    }
    salary_ok = authority.authenticated and authority.has("cash.full")
    for identity in rows:
        if identity.batch.target not in allowed:
            continue
        if identity.document.doc_type == openings.CASH_OPENING_SALARY.code and not salary_ok:
            continue
        # Every row of a batch this person cannot read is hidden, ordinary rows of a
        # restricted batch included (G10-13).
        if identity.batch.restricted_rows and not salary_ok:
            continue
        yield identity


def source_ledger(authority: Authority) -> list[LedgerEntry]:
    """Every source row identity this person may see, mapped to its new record (or kept as
    source-only). Pay rows need payroll.read; salary-paying cash rows need cash.full."""
    authority.require(staging.PREPARE)
    return [
        LedgerEntry(
            source_code=i.source_code,
            source_id=i.source_id,
            file_sha256=i.file_sha256,
            row_number=i.row_number,
            target_kind=i.target_kind,
            target_label=i.target_label,
            document=i.document.number,
            batch_id=i.batch_id,
            batch_name=i.batch.source_name,
        )
        for i in _visible_identities(authority)
    ]


def _opening_documents(batch: StagedBatch) -> list[Any]:
    seen: dict[uuid.UUID, Any] = {}
    for identity in SourceIdentity.objects.filter(batch=batch).select_related("document"):
        if identity.target_kind != openings.SOURCE_ONLY:
            seen.setdefault(identity.document_id, identity.document)
    return sorted(seen.values(), key=lambda d: d.number)


def reconciliation_sheet(authority: Authority, batch_id: uuid.UUID | str) -> dict[str, Any]:
    """The signed sheet of one batch with what was posted, read back from the ledgers."""
    batch = staging.batch_for(authority, batch_id)
    if openings.salary_rows(batch) and not authority.has("cash.full"):
        raise ClinicError(ErrorCode.FORBIDDEN, staging.NOT_VISIBLE)
    documents = _opening_documents(batch) if batch.status == "posted" else []
    posted: list[dict[str, Any]] = []
    stock_total: dict[str, str] = {}
    money_total = 0
    stock_value = Decimal(0)
    unknown_cost = 0
    known_cost = 0
    for document in documents:
        if batch.target == "stock":
            moved = StockMovement.objects.filter(document=document).select_related("item")
            for movement in moved:
                sku = movement.item.sku
                stock_total[sku] = format(
                    (sum_decimal(stock_total.get(sku)) + movement.delta).normalize(), "f"
                )
            for layer in StockLayer.objects.filter(created_by__document=document):
                if layer.unit_cost is None:
                    unknown_cost += 1
                else:
                    known_cost += 1
                    stock_value += layer.original * layer.unit_cost
            posted.append({"document": document.number, "lines": moved.count()})
        else:
            # The opening's own side: cash, supplier or pay account (not the control).
            lines = JournalLine.objects.filter(journal__document=document).exclude(
                account__category="opening_control"
            )
            totals = lines.aggregate(d=Sum("debit_minor"), c=Sum("credit_minor"))
            amount = abs(int(totals["d"] or 0) - int(totals["c"] or 0))
            money_total += amount
            posted.append({"document": document.number, "amount_minor": amount})
    control = JournalLine.objects.filter(
        journal__document__in=documents, account__category="opening_control"
    )
    totals = control.aggregate(d=Sum("debit_minor"), c=Sum("credit_minor"))
    sheet = dict(batch.sheet or {})
    read_back: dict[str, Any] = {"documents": posted}
    if batch.target == "stock":
        read_back["quantities"] = stock_total
        read_back["unknown_cost_rows"] = unknown_cost
        if known_cost:
            read_back["value_minor"] = staging.whole_minor(stock_value)
    elif batch.target != "history":
        read_back["amount_minor"] = money_total
        read_back.update(_parts_read_back(batch, documents))
    differences: dict[str, str] = {}
    if batch.status == "posted" and sheet:
        # The posted figures read back from the ledgers, against the approved control sheet,
        # part by part as well as in total (G10-04).
        approved = sheet.get("control", {})
        figures = {k: v for k, v in read_back.items() if k != "documents"}
        differences = openings._differences(approved, figures)
    cutover = Cutover.objects.filter(group=staging.GROUP_OF.get(batch.target, "")).first()
    return {
        "batch": batch,
        "sheet": sheet,
        "posted": read_back,
        "posted_differences": differences,
        "opening_control": {
            "debit_minor": int(totals["d"] or 0),
            "credit_minor": int(totals["c"] or 0),
            "documents": sorted({d.number for d in documents}),
        },
        "cutover": cutover,
    }


def _parts_read_back(batch: StagedBatch, documents: list[Any]) -> dict[str, dict[str, int]]:
    """Per kind and per supplier (supplier openings) or per account (cash openings), read
    from the posted opening records, never from the staged rows."""
    if batch.target == "supplier":
        by_kind: dict[str, int] = {}
        by_supplier: dict[str, int] = {}
        # Keyed on the supplier's id, shown by the name signed at validation, so renaming a
        # supplier after posting is not a difference (gate round 2).
        signed_name = {
            row.mapped["supplier_id"]: row.mapped["supplier_label"]
            for row in staging.rows_of(batch, ["valid"])
        }
        for opening in SupplierOpening.objects.filter(posted_document__in=documents).select_related(
            "supplier"
        ):
            by_kind[opening.kind] = by_kind.get(opening.kind, 0) + opening.amount_minor
            name = signed_name.get(str(opening.supplier_id), opening.supplier.name)
            by_supplier[name] = by_supplier.get(name, 0) + opening.amount_minor
        return {"by_kind": dict(sorted(by_kind.items())),
                "by_supplier": dict(sorted(by_supplier.items()))}  # fmt: skip
    if batch.target == "cash":
        by_account: dict[str, int] = {}
        for cash in CashOpening.objects.filter(document__in=documents).select_related(
            "cash_account__account"
        ):
            code = cash.cash_account.account.code
            by_account[code] = by_account.get(code, 0) + cash.amount_minor
        return {"by_account": dict(sorted(by_account.items()))}
    return {}


def sum_decimal(text: str | None) -> Decimal:
    return Decimal(text) if text else Decimal(0)


def cutovers(authority: Authority) -> list[Cutover]:
    authority.require(staging.PREPARE)
    return [
        c
        for c in Cutover.objects.select_related("document", "declared_by")
        if may_see_group(authority, c.group)
    ]


# Who may see each type's net on the cutover page: finance reports, pay and salary cash.
DISCLOSURE_NEEDS: Final = {
    "finance.supplier_opening": ("report.finance",),
    openings.CASH_OPENING.code: ("report.finance",),
    openings.CASH_OPENING_SALARY.code: ("report.finance", "cash.full"),
    openings.PAY_OPENING.code: ("payroll.read",),
}


def opening_control_disclosure(authority: Authority | None = None) -> dict[str, int]:
    """Net of every opening control line by document type, a reversal of an opening under its
    own heading ("<type> (reversal)"); any other line is a defect, listed as "Unexpected: <type>"
    (to finance readers) so the page still draws (gate round 2). With an ``authority``, only the
    types that person may read are returned."""
    lines = JournalLine.objects.filter(account__category="opening_control")
    found: dict[str, int] = {}
    for row in lines.values(
        "journal__document__doc_type",
        "journal__document__purpose",
        "journal__document__reversal_of__doc_type",
    ).annotate(d=Sum("debit_minor"), c=Sum("credit_minor")):
        doc_type = row["journal__document__doc_type"]
        if row["journal__document__purpose"] == "reverse":
            original = row["journal__document__reversal_of__doc_type"]
            if original in OPENING_DOCUMENT_TYPES:
                heading, needs = f"{original} (reversal)", DISCLOSURE_NEEDS[original]
            else:
                heading, needs = f"Unexpected: {doc_type} of {original}", ("report.finance",)
        elif doc_type in OPENING_DOCUMENT_TYPES:
            heading, needs = doc_type, DISCLOSURE_NEEDS[doc_type]
        else:
            heading, needs = f"Unexpected: {doc_type}", ("report.finance",)
        if authority is not None and not (authority.authenticated and authority.has(*needs)):
            continue
        found[heading] = found.get(heading, 0) + int(row["d"] or 0) - int(row["c"] or 0)
    return dict(sorted(found.items()))


__all__ = ["declare_cutover", "reconciliation_sheet", "source_ledger"]
