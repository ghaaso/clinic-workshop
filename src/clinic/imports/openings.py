"""Approval and posting of a trial import: typed opening documents through the kernel (S10).

Data model, "Opening entries" (PROPOSED), as built. Every effect is posted inside
:func:`clinic.operations.kernel.run_command` through the owning modules' public services; no
ledger, journal, holding or posted table is written directly, and nothing is bulk-inserted into
holdings.

==================================  =================================  ==========================
Opening (document)                  Debit                              Credit
==================================  =================================  ==========================
Stock (OST) + opening count (CNT)   (no journal: quantity and cost layers only; no supplier debt)
Supplier payable (S06 SOB)          opening control                    supplier payable
Supplier advance (S06 SOB)          supplier advance                   opening control
Supplier credit (S06 SOB)           supplier payable                   opening control
Cash (OCB; OCBR salary account)     cash account                       opening control
Unpaid accrued pay (OPY)            opening control (restricted)       payroll payable
==================================  =================================  ==========================

No opening books a purchase, an expense or payroll expense: an opening says what stood at the
cutoff, so the current period does not recognize it again (T11). A salary-paying account's
opening and every pay opening use the restricted opening control account, so the ordinary
opening control's balance never contains a pay or salary-account figure.

Opening stock: per medicine, the opening layers (quantity, batch, expiry, location, cost known or
unknown) are posted first, then an S05 count of the medicine is started, observed exactly as the
count sheet says and saved as observed at the last instant of the cutoff day (the sheet states
the shelf at the end of that day; a stock batch posts only once the day has ended, G10-20,
GC-01), so the medicine's first reconciliation period opens from that approved opening count,
never from a register copy (notebook amendment). The count records the
sheet's counter as the observer; the person posting is the one who entered it.

Roles: the preparer stages, validates, decides and submits (``staging``); a different person
approves the batch against the control sheet and posts it. The approval is an ``IA*`` document
that records the signed reconciliation sheet; the posting opens one document per opening and an
``IM*`` summary. Locks (D02-08): the batch draft row, then the opening documents, then the items,
scopes and balances of every stock line in one sorted batch (``lock_holdings``), then accounts,
settlements and obligations.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any, Final

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from clinic.catalogue.models import Item, UnitConversion
from clinic.catalogue.services import current_conversions
from clinic.finance import cash as finance_cash
from clinic.finance import ledger as finance_ledger
from clinic.finance import supplier_money
from clinic.finance.ledger import Entry
from clinic.finance.models import Account, CashAccount
from clinic.identity.permissions import Authority
from clinic.imports import cutoffs as import_cutoffs
from clinic.imports import mapping, staging
from clinic.imports.models import (
    CashOpening,
    PayOpening,
    SourceIdentity,
    StagedBatch,
    StagedRow,
    StockOpening,
)
from clinic.inventory import ledger as stock_ledger
from clinic.inventory import services as inventory_services
from clinic.inventory.models import Batch, Location, StockLayer, StockMovement
from clinic.operations import cutoffs, drafts
from clinic.operations import periods as operation_periods
from clinic.operations.kernel import (
    CommandContext,
    DocumentType,
    Outcome,
    Posting,
    register_document_type,
    run_command,
)
from clinic.operations.models import PostedDocument
from clinic.people.models import Employee, PayAccrual, PayPayment
from clinic.reconciliation import counts
from clinic.reconciliation.models import Count
from clinic.shared.errors import ClinicError, ErrorCode
from clinic.shared.money import Money
from clinic.shared.text import normalize_text

CLASS_OF: Final = {
    "stock": "stock",
    "history": "stock",
    "supplier": "finance",
    "cash": "finance",
    "pay": "restricted",
}


def _types(code: str, label: str, prefixes: Mapping[str, str]) -> dict[str, DocumentType]:
    return {
        classification: register_document_type(
            DocumentType(f"{code}.{classification}", prefix, classification, None, label=label)
        )
        for classification, prefix in prefixes.items()
    }


APPROVAL: Final = _types(
    "imports.approval",
    "Import approval",
    {"stock": "IAS", "finance": "IAF", "restricted": "IAR"},
)
BATCH_POST: Final = _types(
    "imports.batch_post",
    "Trial import posted",
    {"stock": "IMS", "finance": "IMF", "restricted": "IMR"},
)
OPENING_STOCK: Final = register_document_type(
    DocumentType("imports.opening_stock", "OST", "stock", "stock.reverse", label="Opening stock")
)
CASH_OPENING: Final = register_document_type(
    DocumentType("imports.cash_opening", "OCB", "finance", "cash.close", label="Opening cash")
)
# The restricted twin for a salary-paying cash account (as S07's ``.salary`` types): its ledger
# account is restricted, and History hides the document without ``cash.full`` (S08 rule).
CASH_OPENING_SALARY: Final = register_document_type(
    DocumentType(
        "imports.cash_opening.salary",
        "OCBR",
        "restricted",
        "cash.close",
        label="Opening cash (salary-paying account)",
    )
)
PAY_OPENING: Final = register_document_type(
    DocumentType(
        "imports.pay_opening",
        "OPY",
        "restricted",
        "payroll.approve",
        label="Opening unpaid pay",
    )
)
APPROVE_OPERATION: Final = "imports.batch.approve"
POST_OPERATION: Final = "imports.batch.post"
APPROVAL_SOURCE: Final = "imports.batch_approval"
POST_SOURCE: Final = "imports.batch"
STOCK_SOURCE: Final = "imports.stock_opening"
CASH_SOURCE: Final = "imports.cash_opening"
PAY_SOURCE: Final = "imports.pay_opening"
EMPLOYEE: Final = "employee"
SOURCE_ONLY: Final = "source_only"
# Restricted opening control: a salary-paying account's and every pay opening's counterpart.
RESTRICTED_CONTROL_CODE: Final = "OPENING_CONTROL_R"

# The capabilities that approve and post a batch, by target (besides staging.PREPARE).
TARGET_CAPABILITIES: Final[dict[str, tuple[str, ...]]] = {
    "stock": ("catalogue.read", "catalogue.edit", "stock.adjust", "count.capture"),
    "supplier": ("supplier.read",),
    "cash": ("cash.close",),
    "pay": ("payroll.read", "payroll.approve"),
    "history": (),
}


def _invalid(message: str, field_name: str | None = None) -> ClinicError:
    return ClinicError(
        ErrorCode.INVALID_VALUE,
        message,
        field_errors={field_name: [message]} if field_name else None,
    )


def _sub_key(key: uuid.UUID, *parts: object) -> uuid.UUID:
    """A command key derived from the outer key: a replay of the outer command never reaches
    the inner ones, and a retried attempt (rolled back) reuses the same keys."""
    return uuid.uuid5(key, ":".join(str(part) for part in parts))


# --- configuration ----------------------------------------------------------------------------


def configure_restricted_control(authority: Authority) -> Account:
    """Create the restricted opening control account if it does not exist (configuration:
    ``clinic.configure`` through the finance ledger; nothing is posted)."""
    authority.require("clinic.configure")
    existing = Account.objects.filter(category="opening_control", restricted=True).first()
    return existing or finance_ledger.create_account(
        authority,
        code=RESTRICTED_CONTROL_CODE,
        name="Opening control (restricted)",
        category="opening_control",
        restricted=True,
    )


def restricted_control() -> Account:
    found = list(
        Account.objects.filter(category="opening_control", is_active=True, restricted=True)[:2]
    )
    if len(found) != 1:
        raise _invalid(
            "The restricted opening control account is not configured; nothing was posted."
        )
    return found[0]


def payroll_payable() -> Account:
    found = list(
        Account.objects.filter(category="payroll_payable", is_active=True, restricted=True)[:2]
    )
    if len(found) != 1:
        raise _invalid("The payroll payable account is not configured; nothing was posted.")
    return found[0]


# --- capabilities -----------------------------------------------------------------------------


def salary_rows(batch: StagedBatch) -> bool:
    return batch.restricted_rows or (
        batch.target == "cash"
        and StagedRow.objects.filter(batch_id=batch.pk, mapped__pays_salaries="yes").exists()
    )


def capabilities_for(batch: StagedBatch) -> tuple[str, ...]:
    """Everything approving and posting this batch needs: the preparer's guard, the target's
    capabilities, S06's capability per opening kind, and ``cash.full`` for a salary account."""
    needed = [staging.PREPARE, *TARGET_CAPABILITIES[batch.target]]
    if batch.target == "supplier":
        kinds = set(
            StagedRow.objects.filter(batch_id=batch.pk, state="valid").values_list(
                "mapped__kind", flat=True
            )
        )
        needed += [supplier_money.OPENING_CAPABILITY[kind] for kind in sorted(kinds)]
    if salary_rows(batch):
        needed.append("cash.full")
    return tuple(dict.fromkeys(needed))


def _batch_for_command(ctx: CommandContext, batch_id: uuid.UUID | str) -> StagedBatch:
    """The batch, found only by a holder of the preparer's guard and its target's reading
    capabilities; anyone else gets the same refusal as for a missing batch."""
    ctx.authority.require(staging.PREPARE)
    batch = StagedBatch.objects.filter(pk=batch_id).first()
    if batch is None or not staging.may_read(ctx.authority, batch):
        raise ClinicError(ErrorCode.FORBIDDEN, staging.NOT_VISIBLE)
    if salary_rows(batch) and not ctx.authority.has("cash.full"):
        raise ClinicError(ErrorCode.FORBIDDEN, staging.NOT_VISIBLE)
    staging.require_not_held(batch)  # real data staged before a revoke goes no further (D11-18)
    return batch


def _lock_for_second_person(ctx: CommandContext, batch_id: uuid.UUID, version: int) -> StagedBatch:
    batch = drafts.lock_draft(StagedBatch, batch_id, version)
    if batch.created_by_id == ctx.actor.pk:
        raise ClinicError(
            ErrorCode.FORBIDDEN,
            "The person who staged this file does not approve or post it.",
            suggested_next_action="Ask the designated reviewer to approve it.",
        )
    return batch


def _refuse_own_pay(ctx: CommandContext, batch: StagedBatch, verb: str) -> None:
    """Nobody approves or posts an opening of their own pay record (as S08's D08-08)."""
    if batch.target != "pay":
        return
    employees = [r.mapped.get("employee") for r in staging.rows_of(batch, ["valid"])]
    if Employee.objects.filter(pk__in=[e for e in employees if e], person_id=ctx.actor.pk).exists():
        raise ClinicError(
            ErrorCode.FORBIDDEN,
            f"You cannot {verb} an opening of your own pay record.",
            suggested_next_action="Ask another holder of the permission.",
        )


def _require_units_unchanged(batch: StagedBatch) -> None:
    """A stock row's base quantity was worked out at validation from the item's stock unit and
    pack: if either changed since, the figure no longer means what was signed (D10-28)."""
    if batch.target != "stock":
        return
    rows = staging.rows_of(batch, ["valid"])
    items = {str(i.pk): i for i in Item.objects.filter(pk__in={r.mapped["item"] for r in rows})}
    current = {
        str(c.pk) for item in items.values() for c in current_conversions(item, batch.cutoff_date)
    }
    places = {
        str(loc.pk): loc
        for loc in Location.objects.filter(pk__in={r.mapped["location_id"] for r in rows})
    }
    for row in rows:
        item = items.get(row.mapped["item"])
        changed = (
            item is None
            or not item.is_active
            or item.base_unit != row.mapped["base_unit"]
            or bool(row.mapped["conversion"] and row.mapped["conversion"] not in current)
        )
        if changed:
            raise _invalid(
                f"Row {row.row_number}: the medicine or its stock unit or pack changed since "
                "validation; nothing was done. Abandon the batch and stage it again."
            )
        place = places.get(row.mapped["location_id"])
        # G10-12: the quantum, the lot and expiry rules and the location validation relied on.
        rule_changed = (
            item is None
            or format(Decimal(item.quantum).normalize(), "f") != row.mapped.get("quantum")
            or ("1" if item.requires_batch else "") != row.mapped.get("requires_batch")
            or ("1" if item.requires_expiry else "") != row.mapped.get("requires_expiry")
            or place is None
            or not place.is_active
            or place.kind != row.mapped["location_kind"]
        )
        if rule_changed:
            raise _invalid(
                f"Row {row.row_number}: the medicine's quantity step, lot or expiry rule, or the "
                "location, changed since validation; nothing was done. Abandon the batch and "
                "stage it again."
            )


# --- approval ---------------------------------------------------------------------------------


def _decimal(value: object) -> Decimal:
    try:
        return Decimal(str(value))
    except InvalidOperation:
        raise _invalid(f"{value!r} on the control sheet is not a number.", "control") from None


def _whole(value: object, what: str) -> int:
    try:
        return int(str(value))
    except ValueError:
        raise _invalid(f"The control sheet's {what} is not a whole number.", "control") from None


def _differences(control: Mapping[str, Any], totals: Mapping[str, Any]) -> dict[str, str]:
    """Every figure where the control sheet and the dry run disagree (empty: they agree). Only
    the control value is named: the reviewer finds the file's figure on the sheet, not here."""
    found: dict[str, str] = {}
    for name in ("rows", "amount_minor"):
        if name in totals and str(control.get(name, "")) != str(totals[name]):
            found[name] = f"control {control.get(name, '(none)')}"
    if "quantities" in totals:
        # Both ways (gate round 2): a value or an unknown-cost count the control gives must be
        # the file's, and the file's must be on the control; an absent count means none.
        if ("value_minor" in totals or "value_minor" in control) and str(
            control.get("value_minor", "")
        ) != str(totals.get("value_minor", "")):
            found["value_minor"] = f"control {control.get('value_minor', '(none)')}"
        if str(control.get("unknown_cost_rows", 0)) != str(totals.get("unknown_cost_rows", 0)):
            found["unknown_cost_rows"] = f"control {control.get('unknown_cost_rows', 0)}"
    # A total can hide two offsetting errors: with more than one account, the control sheet
    # gives each one, and each must agree (D10-27); a supplier file always gives each kind and
    # each supplier, so the money's direction and counterparty are signed (G10-06, round 2).
    for name, what in (("by_kind", "kind"), ("by_account", "account"), ("by_supplier", "supplier")):
        computed_parts = {normalize_text(k): v for k, v in dict(totals.get(name) or {}).items()}
        given_parts = {normalize_text(str(k)): v for k, v in dict(control.get(name) or {}).items()}
        always = name in ("by_kind", "by_supplier") and name in totals
        required = len(computed_parts) > 1 or always
        if not required and not given_parts:
            continue
        for part in sorted(set(computed_parts) | set(given_parts)):
            if str(given_parts.get(part, "")) != str(computed_parts.get(part, "")):
                found[f"{what} {part}"] = f"control {given_parts.get(part, '(none)')}"
    if "quantities" in totals:
        given = {
            normalize_text(str(k)): _decimal(v)
            for k, v in dict(control.get("quantities") or {}).items()
        }
        computed = {normalize_text(k): Decimal(v) for k, v in totals["quantities"].items()}
        shown = {normalize_text(str(k)): str(k) for k in dict(control.get("quantities") or {})}
        shown.update({normalize_text(k): k for k in totals["quantities"]})
        for sku in sorted(set(given) | set(computed)):
            if given.get(sku) != computed.get(sku):
                found[f"quantity {shown[sku]}"] = f"control {given.get(sku, '(none)')}"
    return found


def approve(
    ctx: CommandContext,
    *,
    key: object,
    batch_id: uuid.UUID | str,
    version: int,
    control: Mapping[str, Any],
    note: str = "",
) -> Outcome:
    """Sign the batch's reconciliation sheet: the approved control sheet's figures entered by a
    reviewer who did not stage it must equal the dry run, or nothing is written."""
    batch = _batch_for_command(ctx, batch_id)
    cleaned_note = " ".join(note.split())[:200]
    mapping.require_synthetic_text(cleaned_note, "note", synthetic=staging.synthetic_only())
    entered = {
        "rows": _whole(control.get("rows", -1), "row count"),
        **(
            {"amount_minor": _whole(control["amount_minor"], "amount")}
            if "amount_minor" in control
            else {}
        ),
        **{
            name: {str(k): _whole(v, "breakdown") for k, v in dict(control[name]).items()}
            for name in ("by_kind", "by_account", "by_supplier")
            if control.get(name)
        },
        **{
            name: _whole(control[name], name.replace("_", " "))
            for name in ("value_minor", "unknown_cost_rows")
            if name in control
        },
        **(
            {"quantities": {str(k): str(v) for k, v in dict(control["quantities"]).items()}}
            if "quantities" in control
            else {}
        ),
    }
    payload = {"batch": uuid.UUID(str(batch.pk)), "version": version, "control": entered,
               "note": cleaned_note}  # fmt: skip

    def body(posting: Posting) -> dict[str, Any]:
        locked = _lock_for_second_person(ctx, batch.pk, version)
        if locked.stage != "submitted":
            raise ClinicError(ErrorCode.VERSION_CONFLICT, "Only a submitted batch is approved.")
        if staging.blocking_rows(locked):
            raise _invalid("A row is rejected or unresolved; the batch cannot be approved.")
        _refuse_own_pay(ctx, locked, "approve")
        _require_units_unchanged(locked)
        # The openings post on the cutoff date: refuse now rather than sign what cannot post.
        operation_periods.require_open(locked.cutoff_date)
        # Opening stock is the shelf at the end of the cutoff day: the control sheet vouches
        # for it only once that day has ended (round 2, RR-3).
        if locked.target == "stock" and timezone.localdate(ctx.at) <= locked.cutoff_date:
            raise _invalid(
                f"Opening stock is the shelf at the end of {locked.cutoff_date:%Y-%m-%d}; "
                "approve it once that day has ended. Nothing was approved."
            )
        totals = staging.dry_run(locked)
        differences = _differences(entered, totals)
        if differences:
            # The failing figure is not named: the reviewer would learn the file's figure and
            # could copy it, which the blind entry exists to prevent (G10-05).
            raise _invalid(
                "The control sheet's figures and the file disagree; nothing was approved. "
                "Check every figure against the approved control sheet.",
                "control",
            )
        document = posting.open_document(
            APPROVAL[CLASS_OF[locked.target]],
            source_kind=APPROVAL_SOURCE,
            source_id=locked.pk,
            created_by=locked.created_by,
            reason=f"Approved import {locked.mapping_version} ({totals['rows']} rows)"[:300],
        )
        locked.sheet = {
            "cutoff": locked.cutoff_date.isoformat(),
            "control": entered,
            "dry_run": totals,
            "differences": {},
            "exceptions": [
                {"row": line.row_number, "state": line.state, "detail": line.detail[:200]}
                for line in staging.exception_report(locked)
            ],
            "signed_by": str(ctx.actor.pk),
            "signed_by_label": ctx.actor.display_name
            if hasattr(ctx.actor, "display_name") else str(ctx.actor),
            "signed_at": ctx.at.isoformat(),
            "approval": document.number,
            "note": cleaned_note,
            "status": "Opening under the owner's real-data authorization, not clinic acceptance"
            if staging.holds_real_data(locked)
            or (cleaned_note and not mapping.is_synthetic(cleaned_note))
            else "Synthetic trial evidence, not clinic acceptance",
        }  # fmt: skip
        locked.stage = "approved"
        locked.approved_by = ctx.actor
        locked.approved_at = ctx.at
        locked.approval_document = document
        drafts.save_edit(
            locked,
            at=ctx.at,
            fields=["sheet", "stage", "approved_by", "approved_at", "approval_document"],
        )
        posting.checkpoint("imports.after_approval")
        return {"approval": document.number, "rows": totals["rows"], "stock_effect": "none",
                "cash_effect": "none"}  # fmt: skip

    return run_command(
        ctx,
        operation=APPROVE_OPERATION,
        key=key,
        payload=payload,
        capabilities=capabilities_for(batch),
        classification=CLASS_OF[batch.target],
        body=body,
        restricted=batch.target == "pay",
    )


# --- posting ----------------------------------------------------------------------------------


def _identity(
    posting: Posting,
    batch: StagedBatch,
    row: StagedRow,
    document: PostedDocument,
    *,
    target_kind: str,
    target_id: uuid.UUID,
    label: str,
) -> None:
    """Record the source-to-new-id map row. The unique rules refuse a source row (or a file
    row) that already has one, so the whole posting rolls back (T14) with a plain refusal."""
    if SourceIdentity.objects.filter(
        source_code=batch.mapping.source_code, source_id=row.source_id
    ).exists():
        raise _imported_meanwhile(row)
    try:
        with transaction.atomic():
            _create_identity(
                posting, batch, row, document, target_kind=target_kind, target_id=target_id,
                label=label,
            )  # fmt: skip
    except IntegrityError:
        raise _imported_meanwhile(row) from None


def _imported_meanwhile(row: StagedRow) -> ClinicError:
    return _invalid(
        f"Row {row.row_number} ({row.source_id}) was imported by another file meanwhile; "
        "nothing was posted. Abandon this batch and stage the remaining rows again."
    )


def _create_identity(
    posting: Posting,
    batch: StagedBatch,
    row: StagedRow,
    document: PostedDocument,
    *,
    target_kind: str,
    target_id: uuid.UUID,
    label: str,
) -> None:
    SourceIdentity.objects.create(
        source_code=batch.mapping.source_code,
        source_id=row.source_id,
        file_sha256=batch.source_sha256,
        row_number=row.row_number,
        row=row,
        batch=batch,
        document=document,
        target_kind=target_kind,
        target_id=target_id,
        target_label=label[:160],
        created_at=posting.ctx.at,
    )


def _batch_of(
    item: Item, lot: str, precision: str, expiry: date | None, authority: Authority
) -> Batch:
    """The recorded batch with this lot and expiry, or a new one (S01 rules: known lot and
    expiry are verified, anything else held; the same lot with another expiry is quarantined)."""
    lot_key = normalize_text(lot)
    if lot_key:
        found = Batch.objects.filter(
            item=item, lot_key=lot_key, expiry_date=expiry, expiry_precision=precision
        ).first()
        if found is not None:
            return found
    return inventory_services.register_batch(
        authority, item, lot=lot, expiry_date=expiry, expiry_precision=precision
    )


def _post_stock(posting: Posting, batch: StagedBatch, rows: Sequence[StagedRow]) -> dict[str, Any]:
    ctx = posting.ctx
    # The opening is the shelf at the end of its cutoff day, as for cash and pay (G10-20,
    # D10-40; root gate GC-01): it posts once that day has ended, so nothing of the cutoff day
    # can be entered after it and counted again.
    if timezone.localdate(ctx.at) <= batch.cutoff_date:
        raise _invalid(
            f"Opening stock is the shelf at the end of {batch.cutoff_date:%Y-%m-%d}; post it "
            "once that day has ended. Nothing was posted."
        )
    by_item: dict[str, list[StagedRow]] = {}
    for row in rows:
        by_item.setdefault(row.mapped["item"], []).append(row)
    item_ids = sorted(by_item)
    items = {str(item.pk): item for item in Item.objects.filter(pk__in=item_ids)}
    # Documents tier: every opening document first.
    documents = {
        ident: posting.open_document(
            OPENING_STOCK,
            source_kind=STOCK_SOURCE,
            source_id=uuid.uuid5(batch.pk, ident),
            source_date=batch.cutoff_date,
            posting_date=batch.cutoff_date,
            created_by=batch.created_by,
            reason=f"Opening stock of {items[ident].sku} at {batch.cutoff_date} (import "
            f"{batch.mapping_version})"[:300],
        )
        for ident in item_ids
    }
    # Catalogue tier: the batches (registering one locks its item, as S01 does).
    batches: dict[uuid.UUID, Batch] = {}
    for ident in item_ids:
        for row in by_item[ident]:
            values = row.mapped
            expiry = date.fromisoformat(values["expiry_date"]) if values["expiry_date"] else None
            batches[row.pk] = _batch_of(
                items[ident], values["lot"], values["expiry_precision"], expiry, ctx.authority
            )
    locations = {
        str(loc.pk): loc
        for loc in Location.objects.filter(pk__in={r.mapped["location_id"] for r in rows})
    }
    for row in rows:
        place = locations.get(row.mapped["location_id"])
        if place is None or not place.is_active:
            raise _invalid(
                f"Row {row.row_number}'s location is no longer active; nothing was posted."
            )
    conversions = {
        str(c.pk): c
        for c in UnitConversion.objects.filter(
            pk__in=[r.mapped["conversion"] for r in rows if r.mapped["conversion"]]
        )
    }
    # Items tier: freeze the pack versions now (their item rows, FOR NO KEY UPDATE), not in
    # lock_holdings after the scopes, which put an item lock after a scope lock and could
    # deadlock with a receipt of the medicine (root gate KF-08, D02-38).
    stock_ledger.freeze_conversions(posting, conversions.values())
    # Stock tier: every scope of every counted location of these items, then the balances.
    stock_ledger.lock_scopes(
        (ident, location.pk) for ident in item_ids for location in counts.count_locations()
    )
    stock_ledger.lock_holdings(
        posting,
        [(batches[row.pk], locations[row.mapped["location_id"]]) for row in rows],
        conversions.values(),
    )
    posting.checkpoint("imports.after_stock_locks")
    summary: dict[str, Any] = {"openings": [], "counts": []}
    for ident in item_ids:
        item = items[ident]
        document = documents[ident]
        if (
            StockOpening.objects.filter(item=item).exists()
            or StockMovement.objects.filter(batch__item=item).exists()
            or Count.objects.filter(item=item).exclude(status="abandoned").exists()
        ):
            raise _invalid(
                f"{item.sku} already has stock records; its opening must be its first record."
            )
        item_rows = by_item[ident]
        lines = [
            stock_ledger.StockLine(
                line_no=number,
                kind="opening",
                batch=batches[row.pk],
                location=locations[row.mapped["location_id"]],
                delta=Decimal(row.mapped["base_quantity"]),
                unit_cost=Decimal(row.mapped["cost_per_base"])
                if row.mapped["cost_per_base"]
                else None,
                origin_date=batch.cutoff_date,
                entered_quantity=Decimal(row.mapped["quantity"])
                if row.mapped["conversion"]
                else None,
                conversion=conversions.get(row.mapped["conversion"]),
                reason=f"Opening, import row {row.row_number}",
            )
            for number, row in enumerate(item_rows, start=1)
        ]
        movements = stock_ledger.post_lines(posting, document, lines)
        posting.checkpoint("imports.after_opening_lines")
        # The opening count (S05): started after the opening lines, so its book is exactly the
        # opened quantities, and observed as the count sheet says.
        with import_cutoffs.posting_batch(batch.pk):  # its own batch does not hold it (GD-03)
            count = counts.start(
                ctx.authority, item=item, key=_sub_key(posting.key, "count", ident)
            )
        if StockMovement.objects.filter(batch__item=item).exclude(document=document).exists():
            raise _invalid(f"{item.sku} received stock meanwhile; nothing was posted.")
        for row in item_rows:
            count.refresh_from_db()
            counts.record_observation(
                ctx.authority,
                count.pk,
                count.version,
                batch=batches[row.pk],
                location=locations[row.mapped["location_id"]],
                observed=row.mapped["base_quantity"],
                method=row.mapped["method"],
                observer_name=row.mapped["counted_by"],
            )
        count.refresh_from_db()
        # Observed at the end of the cutoff day, which is what the sheet's figures state.
        with import_cutoffs.posting_batch(batch.pk):
            saved = counts.save(
                ctx, key=_sub_key(posting.key, "count-save", ident), count_id=count.pk,
                version=count.version, observed_at=cutoffs.end_of_day(batch.cutoff_date),
            )  # fmt: skip
        posting.checkpoint("imports.after_opening_count")
        unknown = sum(1 for line in lines if line.unit_cost is None)
        StockOpening.objects.create(
            item=item,
            batch=batch,
            document=document,
            count=count,
            cutoff_date=batch.cutoff_date,
            lines=len(lines),
            unknown_cost_lines=unknown,
        )
        for row, movement in zip(item_rows, movements, strict=True):
            layer = StockLayer.objects.get(created_by=movement)
            _identity(
                posting, batch, row, document, target_kind="inventory.stock_layer",
                target_id=layer.pk, label=f"{document.number} line {movement.line_no} "
                f"({item.sku}, layer)",
            )  # fmt: skip
        summary["openings"].append(document.number)
        summary["counts"].append(saved.document_number)
    return summary


def _post_supplier(
    posting: Posting, batch: StagedBatch, rows: Sequence[StagedRow]
) -> dict[str, Any]:
    ctx = posting.ctx
    numbers = []
    for row in rows:
        opening = row.supplier_opening
        if opening is None:
            raise _invalid(f"Row {row.row_number} has no opening draft; submit the batch again.")
        # The marker S06's post_opening asks for an import's draft (G10-16, D10-40): only this
        # approved batch's own posting posts it.
        with import_cutoffs.posting_batch(batch.pk):
            outcome = supplier_money.post_opening(
                ctx,
                key=_sub_key(posting.key, "supplier", row.pk),
                opening_id=opening.pk,
                version=opening.version,
                posting_date=batch.cutoff_date,
            )
        document = PostedDocument.objects.get(pk=outcome.document_id)
        _identity(
            posting, batch, row, document, target_kind="finance.supplier_opening",
            target_id=opening.pk, label=f"{document.number} ({row.mapped['supplier_label']}, "
            f"{row.mapped['kind']})",
        )  # fmt: skip
        numbers.append(document.number)
    return {"openings": numbers}


def _post_cash(posting: Posting, batch: StagedBatch, rows: Sequence[StagedRow]) -> dict[str, Any]:
    ctx = posting.ctx
    currency = finance_ledger.ledger_currency()
    accounts = {
        str(c.pk): c
        for c in CashAccount.objects.select_related("account").filter(
            pk__in=[r.mapped["cash_account"] for r in rows]
        )
    }
    ordinary = finance_cash.control_account("opening_control")
    salary_control = (
        restricted_control() if any(c.pays_salaries for c in accounts.values()) else None
    )
    documents = {}
    for row in rows:
        cash = accounts[row.mapped["cash_account"]]
        if cash.pays_salaries and not ctx.authority.has("cash.full"):
            raise ClinicError(ErrorCode.FORBIDDEN, staging.NOT_VISIBLE)
        documents[row.pk] = posting.open_document(
            CASH_OPENING_SALARY if cash.pays_salaries else CASH_OPENING,
            source_kind=CASH_SOURCE,
            source_id=uuid.uuid5(batch.pk, str(cash.pk)),
            source_date=batch.cutoff_date,
            posting_date=batch.cutoff_date,
            created_by=batch.created_by,
            reason=f"Opening cash of {cash.account.code} at {batch.cutoff_date}"[:300],
        )  # fmt: skip
    finance_cash.lock_accounts(
        [
            *(c.account for c in accounts.values()),
            ordinary,
            *([salary_control] if salary_control else []),
        ]
    )
    # Under the restricted opening control account's lock, which every pay opening takes too
    # (GC-08): a salary account's opening shares the pay openings' cutoff.
    if salary_control is not None and staging.pay_cutoffs_differ(batch.cutoff_date):
        raise _invalid(staging.SHARED_PAY_CUTOFF + " Nothing was posted.")
    numbers = []
    for row in rows:
        cash = accounts[row.mapped["cash_account"]]
        document = documents[row.pk]
        # Under the account locks, which S07's postings and closes take too (G10-01, G10-12).
        if (
            CashOpening.objects.filter(cash_account=cash).exists()
            or staging.cash_recorded(cash)
            or not cash.account.is_active
            or (cash.pays_salaries and not batch.restricted_rows)
        ):
            raise _invalid(
                f"{cash.account.code} already has an opening, postings or a close, is inactive, "
                "or began paying salaries since staging; nothing was posted."
            )
        amount = Money(int(row.mapped["amount"]), currency)
        control = ordinary
        if cash.pays_salaries:
            control = salary_control or restricted_control()
        finance_ledger.post_journal(
            posting,
            document,
            purpose="cash_opening",
            entries=[Entry(cash.account, debit=amount), Entry(control, credit=amount)],
        )
        made = CashOpening.objects.create(
            cash_account=cash,
            batch=batch,
            document=document,
            cutoff_date=batch.cutoff_date,
            amount_minor=amount.minor,
            currency_code=currency.code,
            evidence=row.mapped["evidence"][:300],
        )
        _identity(
            posting, batch, row, document, target_kind="imports.cash_opening",
            target_id=made.pk, label=f"{document.number} ({cash.account.code})",
        )  # fmt: skip
        numbers.append(document.number)
        posting.checkpoint("imports.after_cash_opening")
    return {"openings": numbers}


def _post_pay(posting: Posting, batch: StagedBatch, rows: Sequence[StagedRow]) -> dict[str, Any]:
    ctx = posting.ctx
    currency = finance_ledger.ledger_currency()
    employee_ids = sorted({row.mapped["employee"] for row in rows})
    # Staff records first (as S08 locks a staff row while adding an accrual).
    employees = {
        str(e.pk): e
        for e in Employee.objects.select_for_update(no_key=True)
        .filter(pk__in=employee_ids)
        .order_by("id")
    }
    for employee in employees.values():
        if employee.person_id is not None and employee.person_id == ctx.actor.pk:
            raise ClinicError(
                ErrorCode.FORBIDDEN,
                "You cannot post an opening of your own pay record.",
                suggested_next_action="Ask another holder of the permission.",
            )
    documents = {
        row.pk: posting.open_document(
            PAY_OPENING,
            source_kind=PAY_SOURCE,
            source_id=uuid.uuid5(batch.pk, str(row.pk)),
            source_date=batch.cutoff_date,
            posting_date=batch.cutoff_date,
            created_by=batch.created_by,
            reason="Opening unpaid pay (restricted)",
        )
        for row in rows
    }
    control, payable = restricted_control(), payroll_payable()
    finance_cash.lock_accounts([control, payable])
    # Under the restricted opening control account's lock, which a salary account's opening
    # takes too (GC-08, GC-12): every pay opening and salary account opening share one cutoff.
    if staging.pay_cutoffs_differ(batch.cutoff_date):
        raise _invalid(staging.SHARED_PAY_CUTOFF + " Nothing was posted.")
    for row in rows:
        employee = employees[row.mapped["employee"]]
        basis = row.mapped["basis"]
        reference = row.mapped.get("reference", "")
        reference_key = normalize_text(reference) if basis == "detailed" else ""
        standing = staging.standing_pay_openings(employee)
        overlap = (
            (basis == "aggregate" and standing)
            or (basis == "detailed" and any(o.basis == "aggregate" for o in standing))
            or (basis == "detailed" and any(o.reference_key == reference_key for o in standing))
        )
        accrued = PayAccrual.objects.filter(
            employee=employee, status="posted", period__start__lte=batch.cutoff_date
        ).values_list("posted_document_id", flat=True)
        # A payment dated on or before the cutoff is in the opening's unpaid figure already
        # (G10-20, D10-40); read under the payroll payable lock, which S08's payments take.
        paid = (
            PayPayment.objects.filter(employee=employee)
            .filter(
                Q(document__posting_date__lte=batch.cutoff_date)
                | Q(payment__paid_date__lte=batch.cutoff_date)
            )
            .values_list("document_id", flat=True)
        )
        # A recorded pay period running across the cutoff could then never be accrued and
        # would block the days after it (review round 1, R1-3); its own message says the way
        # out (GC-11).
        across = staging.period_across(employee, batch.cutoff_date)
        if across is not None:
            raise _invalid(
                f"Row {row.row_number}: {staging.across_message(across)} Nothing was posted."
            )
        if overlap or staging._standing(accrued) or staging._standing(paid):
            raise _invalid(
                f"Row {row.row_number} would count pay already recorded; nothing was posted."
            )
        document = documents[row.pk]
        amount = Money(int(row.mapped["amount"]), currency)
        due = date.fromisoformat(row.mapped["due_date"]) if row.mapped.get("due_date") else None
        obligation = finance_ledger.recognize_obligation(
            posting, document, kind="opening", counterparty_kind=EMPLOYEE,
            counterparty_id=employee.pk, amount=amount, due_date=due, restricted=True,
        )  # fmt: skip
        finance_ledger.post_journal(
            posting,
            document,
            purpose="pay_opening",
            entries=[
                Entry(control, debit=amount),
                Entry(payable, credit=amount, obligation=obligation, counterparty_kind=EMPLOYEE,
                      counterparty_id=employee.pk),
            ],
        )  # fmt: skip
        made = PayOpening.objects.create(
            employee=employee,
            basis=basis,
            reference=reference[:64],
            reference_key=reference_key,
            batch=batch,
            document=document,
            obligation=obligation,
            cutoff_date=batch.cutoff_date,
            due_date=due,
            amount_minor=amount.minor,
            currency_code=currency.code,
            evidence=row.mapped["evidence"][:300],
        )
        _identity(
            posting, batch, row, document, target_kind="imports.pay_opening",
            target_id=made.pk, label=f"{document.number} ({employee.staff_code})",
        )  # fmt: skip
        posting.checkpoint("imports.after_pay_opening")
    return {"openings": [documents[row.pk].number for row in rows]}


POSTERS: Final = {
    "stock": _post_stock,
    "supplier": _post_supplier,
    "cash": _post_cash,
    "pay": _post_pay,
}


def post(ctx: CommandContext, *, key: object, batch_id: uuid.UUID | str, version: int) -> Outcome:
    """Post an approved batch once: every opening, or nothing."""
    batch = _batch_for_command(ctx, batch_id)
    payload = {"batch": uuid.UUID(str(batch.pk)), "version": version}

    def body(posting: Posting) -> dict[str, Any]:
        locked = _lock_for_second_person(ctx, batch.pk, version)
        if locked.stage != "approved":
            raise ClinicError(ErrorCode.VERSION_CONFLICT, "Approve the batch before posting it.")
        staging._require_not_cut_over(locked.target)
        rows = staging.rows_of(locked, ["valid"]) if locked.target != "history" else []
        _require_units_unchanged(locked)
        for row in [*rows, *staging.rows_of(locked, ["source_only"])]:
            if SourceIdentity.objects.filter(
                source_code=locked.mapping.source_code, source_id=row.source_id
            ).exists():
                raise _imported_meanwhile(row)
        result: dict[str, Any] = {"target": locked.target}
        if locked.target in POSTERS:
            if not rows:
                raise _invalid("No row of this batch would post.")
            result.update(POSTERS[locked.target](posting, locked, rows))
        summary = posting.open_document(
            BATCH_POST[CLASS_OF[locked.target]],
            source_kind=POST_SOURCE,
            source_id=locked.pk,
            created_by=locked.created_by,
            reason=f"Trial import {locked.mapping_version} posted"[:300],
        )
        if locked.approval_document is not None:
            posting.depends_on(summary, locked.approval_document, "approved_by")
        for row in staging.rows_of(locked, ["source_only"]):
            _identity(
                posting, locked, row, summary, target_kind=SOURCE_ONLY, target_id=row.pk,
                label=f"{summary.number} row {row.row_number} (source-only)",
            )  # fmt: skip
        drafts.mark_posted(locked, summary, at=ctx.at)
        posting.checkpoint("imports.after_batch_post")
        result["batch"] = summary.number
        result["rows"] = len(rows)
        if locked.target == "pay":
            return {"batch": summary.number}
        return result

    return run_command(
        ctx,
        operation=POST_OPERATION,
        key=key,
        payload=payload,
        capabilities=capabilities_for(batch),
        classification=CLASS_OF[batch.target],
        body=body,
        restricted=batch.target == "pay",
    )


# --- reversal rule ----------------------------------------------------------------------------


def no_reversal_of_own_pay_opening(ctx: CommandContext, original: PostedDocument) -> None:
    """A pay opening is reversed by a holder who neither staged nor approved its batch, and
    never by the person the staff record is linked to (as S08's D08-08 and D08-21)."""
    if original.doc_type != PAY_OPENING.code:
        return
    opening = (
        PayOpening.objects.select_related("employee", "batch").filter(document=original).first()
    )
    if opening is None:
        return
    me = ctx.actor.pk
    if opening.employee.person_id is not None and opening.employee.person_id == me:
        raise ClinicError(
            ErrorCode.FORBIDDEN,
            "You cannot reverse a document of your own pay record.",
            suggested_next_action="Ask another holder of the permission.",
        )
    if me in (opening.batch.created_by_id, opening.batch.approved_by_id):
        raise ClinicError(
            ErrorCode.FORBIDDEN,
            "The person who staged or approved this opening does not reverse it.",
            suggested_next_action="Ask another holder of the approval permission.",
        )


def reversed_stock_opening_sets_its_count_aside(
    ctx: CommandContext, original: PostedDocument
) -> None:
    """Reversing a stock opening sets its opening count aside in the same transaction (root
    gate round 3, GE-03; D10-40): otherwise the next count's period would open from the
    reversed opening's observation and read the reversal as a negative receipt, reporting
    found stock. Refused, with S05's reason, while the opening count is not the medicine's
    latest count or something was posted, assigned or acknowledged from it: reverse or set
    aside that first. Registered as a reversal check; it runs before anything is posted and
    rolls back with the reversal."""
    from clinic.reconciliation import periods

    opening = StockOpening.objects.filter(document=original).first()
    if opening is None:
        return
    try:
        periods.set_aside_reversed_opening(
            opening.count_id, actor=ctx.actor, at=ctx.at,
            reason=f"Stock opening {original.number} reversed",
        )  # fmt: skip
    except ClinicError as error:
        raise ClinicError(
            error.code,
            f"This stock opening's count cannot be set aside, so the opening is not reversed: "
            f"{error.message}",
            suggested_next_action=error.suggested_next_action,
        ) from error


__all__ = ["approve", "configure_restricted_control", "post"]
