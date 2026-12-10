"""Typed stock adjustments with a maker and a separate reviewer (S05; T06; notebook section 4.4).

An adjustment is a posted stock document (``ADJ``, classification stock, reversed with
``stock.reverse``) whose movements are of kind ``adjustment`` and carry a reason code; it is
never a return and never an issue, and it creates no bill, no cash and no pay record. Reasons:

- ``count_correction``: applies a saved count's differences (observed minus book at the cutoff)
  to the *current* balance, never setting stock to the old observed number (SYN-01: book 75,
  count 73, an issue of 3 after the count, then -2 ends at 70). The cause stays unresolved
  unless a case later records a supported one. A positive difference (found stock) is approved
  the same way and creates a layer of unknown cost.
- ``count_derived_usage``: in count-derived mode, the bill-supported part of a period's usage,
  linked to the period's bill lines (``periods.post_usage``).
- ``expiry_disposal``, ``damage_after_acceptance``, ``other_approved``: reviewed decreases
  outside a count (UI-13), so that returns and expiry never fall inside a period's usage.
  Damage found at delivery stays in rejected custody (S03) and is never adjusted here.

Maker and reviewer are separate people: a non-count adjustment is prepared as a draft by one
``stock.adjust`` holder and posted by another; a count's differences are applied by a
``stock.adjust`` holder who did not save that count's observations.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any, Final

from django.db import transaction

from clinic.identity.models import User
from clinic.identity.permissions import Authority
from clinic.inventory import ledger
from clinic.inventory.models import Batch, Location, StockBalance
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
from clinic.reconciliation import counts, followups
from clinic.reconciliation.models import (
    NON_COUNT_REASON_NAMES,
    REASON_TEXT,
    AdjustmentDraft,
    Count,
    CountLine,
    CountScope,
    CountSetAside,
)
from clinic.shared.errors import ClinicError, ErrorCode
from clinic.shared.quantity import Quantity

ADJUST: Final = "stock.adjust"
NON_COUNT_OPERATION: Final = "stock.adjust.post"
COUNT_OPERATION: Final = "stock.adjust.count"
DRAFT_SOURCE: Final = "reconciliation.adjustment"
# One application of a count's differences, whichever path posts it (count correction here or
# count-derived usage in ``periods``): the kernel's unique source refuses a second.
COUNT_SOURCE: Final = "reconciliation.count_adjustment"
ADJUSTMENT = register_document_type(
    DocumentType("adjustment", "ADJ", "stock", "stock.reverse", label="Stock adjustment")
)
EVIDENCE_LIMIT: Final = 200
NOTE_LIMIT: Final = 200
NOT_VISIBLE: Final = "You cannot perform or view this."
SEPARATE: Final = (
    "Maker and reviewer stay separate: a second person who may adjust stock reviews and posts this."
)


def separation_required(message: str) -> ClinicError:
    """The maker asked to review, apply or post their own record (kernel follow-up, G05-24;
    INVALID_VALUE before it)."""
    return ClinicError(ErrorCode.SEPARATION_REQUIRED, message)


def _invalid(message: str, **field_errors: str) -> ClinicError:
    return ClinicError(
        ErrorCode.INVALID_VALUE,
        message,
        field_errors={key: [value] for key, value in field_errors.items()} or None,
    )


def _text(value: str, limit: int, field: str, what: str, *, required: bool) -> str:
    cleaned = " ".join((value or "").split())
    if required and not cleaned:
        raise _invalid(f"Give the {what}.", **{field: "Required."})
    if len(cleaned) > limit:
        raise _invalid(f"The {what} is longer than {limit} characters.", **{field: "Too long."})
    return cleaned


def actor(authority: Authority) -> User:
    if authority.user is None or not authority.authenticated:
        raise ClinicError(ErrorCode.AUTH_EXPIRED, "Sign in again to continue.")
    return authority.user


# --- outside a count: expiry disposal, damage after acceptance, other approved (UI-13) --------


def _check(reason: str, batch: Batch, location: Location, quantity: object) -> Decimal:
    if reason not in NON_COUNT_REASON_NAMES:
        raise _invalid(
            "Choose expiry disposal, damage after acceptance or another approved reason. A "
            "supplier return is dispatched as a return, and a count difference is applied from "
            "its count.",
            reason="Choose a reason.",
        )
    if not location.is_active:
        raise _invalid("That location is not active.", batch="Choose again.")
    item = batch.item
    amount = Quantity.of(quantity, item.base_unit).require_multiple_of(item.quantum).amount
    if amount <= 0:
        raise _invalid("Enter the quantity removed, more than zero.", quantity="More than zero.")
    held = StockBalance.objects.filter(batch=batch, location=location).first()
    if held is None or held.quantity < amount:
        raise ClinicError(
            ErrorCode.INSUFFICIENT_STOCK,
            "Available quantity changed; review this line.",
            field_errors={"quantity": ["More than is recorded for this batch here."]},
        )
    return amount


def prepare(
    authority: Authority,
    *,
    reason: str,
    batch: Batch,
    location: Location,
    quantity: object,
    evidence: str,
) -> AdjustmentDraft:
    """The maker's draft: reason code, batch at a location, quantity removed, evidence."""
    authority.require(ADJUST)
    user = actor(authority)
    amount = _check(reason, batch, location, quantity)
    note = _text(evidence, EVIDENCE_LIMIT, "evidence", "evidence", required=True)
    with transaction.atomic():
        return AdjustmentDraft.objects.create(
            created_by=user,
            created_at=authority.at,
            updated_at=authority.at,
            reason_code=reason,
            batch=batch,
            location=location,
            quantity=amount,
            evidence=note,
        )


def _own(authority: Authority, draft_id: uuid.UUID | str, version: int) -> AdjustmentDraft:
    user = actor(authority)
    if not AdjustmentDraft.objects.filter(pk=draft_id, created_by=user).exists():
        raise ClinicError(ErrorCode.FORBIDDEN, NOT_VISIBLE)
    return drafts.lock_draft(AdjustmentDraft, draft_id, version)


def abandon(authority: Authority, draft_id: uuid.UUID | str, version: int, *, reason: str) -> None:
    authority.require(ADJUST)
    with transaction.atomic():
        draft = _own(authority, draft_id, version)
        drafts.abandon(draft, at=authority.at, reason=reason)


def post(ctx: CommandContext, *, key: object, draft_id: uuid.UUID | str, version: int) -> Outcome:
    """The reviewer posts another person's draft once, at the version they saw."""
    draft_uuid = uuid.UUID(str(draft_id))

    def body(posting: Posting) -> dict[str, Any]:
        draft = drafts.lock_draft(AdjustmentDraft, draft_uuid, version)
        if draft.created_by_id == ctx.actor.pk:
            raise separation_required(SEPARATE)
        batch = Batch.objects.select_related("item").get(pk=draft.batch_id)
        location = Location.objects.get(pk=draft.location_id)
        document = posting.open_document(
            ADJUSTMENT,
            source_kind=DRAFT_SOURCE,
            source_id=draft.pk,
            created_by=draft.created_by,
            # The removal happened when the maker drafted it (gate G05-01): a count observed
            # between the draft and its posting becomes stale instead of absorbing it twice.
            occurred_at=draft.created_at,
            reason=f"{REASON_TEXT[draft.reason_code]}: {draft.evidence}"[:300],
        )
        # Under the scope lock: a removal drafted before the medicine's opening count is
        # refused, not left to make the opening count stale (G10-20, D05-32).
        ledger.lock_scopes([(batch.item_id, location.pk)])
        cutoffs.refuse_stock_before_opening(
            batch.item_id, event_at=document.occurred_at, dates=[document.posting_date],
            drafted_at=draft.created_at, field="quantity",
        )  # fmt: skip
        movements = ledger.post_lines(
            posting,
            document,
            [
                ledger.StockLine(
                    line_no=1,
                    kind="adjustment",
                    batch=batch,
                    location=location,
                    delta=-draft.quantity,
                    reason=draft.reason_code,
                )
            ],
        )
        posting.checkpoint("adjustment.after_lines")
        drafts.mark_posted(draft, document, at=ctx.at)
        return {
            "reason": draft.reason_code,
            "quantity": str(draft.quantity),
            "movements": len(movements),
            "maker": draft.created_by.username,
            "financial_effect": "none",
        }

    return run_command(
        ctx,
        operation=NON_COUNT_OPERATION,
        key=key,
        payload={"draft": draft_uuid, "version": version},
        capabilities=(ADJUST,),
        classification="stock",
        body=body,
    )


# --- applying a count's differences (UI-39, full capture or a first count) --------------------


def recorder(count: Count) -> uuid.UUID | None:
    """Who saved the count's observations (the maker of its differences)."""
    document = count.posted_document
    return document.posted_by_id if document is not None else None


def count_lines(
    posting: Posting, count: Count, *, split: dict[int, Decimal] | None = None
) -> list[ledger.StockLine]:
    """The count's differences as stock lines: each counted line's observed minus book, applied
    to the current balance. ``split`` gives, per count line number, the part of a decrease that
    is bill-supported usage (count-derived mode); the rest is a count correction."""
    lines: list[ledger.StockLine] = []
    number = 0
    for line in count.lines.select_related("batch", "batch__item", "location").order_by("line_no"):
        delta = counts.line_delta(line)
        if not delta:
            continue
        usage = (split or {}).get(line.line_no, Decimal(0))
        parts = [("count_derived_usage", -usage), ("count_correction", delta + usage)]
        for reason, part in parts:
            if part == 0:
                continue
            number += 1
            lines.append(
                ledger.StockLine(
                    line_no=number,
                    kind="adjustment",
                    batch=line.batch,
                    location=line.location,
                    delta=part,
                    reason=reason,
                )
            )
    return lines


def lock_applicable(ctx: CommandContext, count_id: uuid.UUID) -> Count:
    """Documents tier: the saved count, held FOR UPDATE so its differences are applied by one
    command at a time; the kernel's unique source refuses a second application."""
    count = Count.objects.select_for_update().filter(pk=count_id).first()
    if count is None or count.status != "posted":
        raise _invalid("Only a saved count's differences can be applied.")
    if CountSetAside.objects.filter(count=count).exists():
        raise _invalid("This count was set aside; count the medicine again instead.")
    # A count observed at or before the medicine's opening count is already in that opening
    # (G10-20, D05-32; review round 1, R1-1): applying it, for example once the opening
    # count was set aside, would add its differences to the opening stock a second time.
    # Checked here for an early answer and again under the scope locks in lock_fresh (GC-05).
    cutoffs.refuse_count_before_opening(count.item_id, count.pk, count.observed_at)
    if ctx.actor.pk in makers(count):
        raise separation_required(
            "Maker and reviewer stay separate: you entered or saved this count's observations, "
            "so a second person reviews and applies its differences."
        )
    return count


def makers(count: Count) -> set[uuid.UUID]:
    """Everyone who entered an observation of the count or saved it."""
    people = set(
        CountLine.objects.filter(count=count, entered_by__isnull=False).values_list(
            "entered_by_id", flat=True
        )
    )
    saved = recorder(count)
    if saved is not None:
        people.add(saved)
    return people


def lock_fresh(count: Count) -> None:
    """Stock tier: lock the counted scopes (in the ledger's order; a count in progress is
    COUNT_IN_PROGRESS) and only then check that the count is not stale, is still the item's
    latest and has no unposted earlier draft, so none of these changes between the checks and
    the lines (gate G05-01, G05-02)."""
    locations = CountScope.objects.filter(count=count).values_list("location_id", flat=True)
    ledger.lock_scopes((count.item_id, location) for location in locations)
    # Under the scope locks S10 posts an opening under (G10-20, GC-05).
    cutoffs.refuse_count_before_opening(count.item_id, count.pk, count.observed_at)
    counts.require_fresh(count)
    counts.require_current(count)


def apply_count(
    ctx: CommandContext, *, key: object, count_id: uuid.UUID | str, note: str = ""
) -> Outcome:
    """Apply a saved count's differences as count corrections (UI-39)."""
    count_uuid = uuid.UUID(str(count_id))
    cleaned = _text(note, NOTE_LIMIT, "note", "note", required=False)

    def body(posting: Posting) -> dict[str, Any]:
        count = lock_applicable(ctx, count_uuid)
        followups.require_count_correction_path(count)
        # Documents tier: the bills of the period this count closes are held, so none is
        # reversed under the posted correction without reversing it first (DEPENDENT_POSTINGS).
        bills = followups.hold_period_bills(count)
        lines = count_lines(posting, count)
        if not lines:
            raise _invalid("This count found no difference; there is nothing to apply.")
        document = posting.open_document(
            ADJUSTMENT,
            source_kind=COUNT_SOURCE,
            source_id=count.pk,
            created_by=maker_of(count),
            reason=(cleaned or "Count correction; cause unresolved")[:300],
        )
        for bill in bills:
            posting.depends_on(document, bill, "count_correction")
        lock_fresh(count)
        # Stock tier: post_lines locks the item's scopes (a new count's gate refuses) and
        # applies each difference to the balance as it is now.
        movements = ledger.post_lines(posting, document, lines)
        posting.checkpoint("adjustment.after_lines")
        result: dict[str, Any] = {
            "count": str(count.pk),
            "movements": len(movements),
            "net_change": str(sum((Decimal(str(line.delta)) for line in lines), Decimal(0))),
            "cause": "unresolved",
            "financial_effect": "none",
        }
        result.update(followups.after_count_applied(posting, count, document))
        return result

    return run_command(
        ctx,
        operation=COUNT_OPERATION,
        key=key,
        payload={"count": count_uuid, "note": cleaned},
        capabilities=(ADJUST,),
        classification="stock",
        body=body,
    )


def maker_of(count: Count) -> User:
    document = count.posted_document
    if document is None:
        raise RuntimeError("A saved count has its document.")
    return document.posted_by


def applied_document(count: Count) -> PostedDocument | None:
    """The adjustment that applied this count's differences, if any (reversed or not)."""
    return PostedDocument.objects.filter(
        source_kind=COUNT_SOURCE, source_id=count.pk, purpose="post"
    ).first()
