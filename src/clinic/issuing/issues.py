"""Issue drafts and the issue post command (S04; T03, T04, T05, T13, T19).

A counter user (``issue.create``) saves step 1 (item, quantity, FEFO suggestion or an explicit
batch with a reason) and step 2 (purpose, a bill reference in full-capture mode or one of the
fixed pending reasons, when it happened); only the person who started a draft edits it, at the
version they saw (``operations.drafts``). Posting (``issue.post``) is one kernel command,
document type ``issue`` (prefix ``ISS``), reversed through History with ``stock.reverse``. In one
transaction, in the kernel's lock order (D02-08):

1. the draft row (``drafts.lock_draft``: the poster's own, checked first, then still a draft at
   the version the poster saw), then the posted-document header (period control, ``ISS``
   counter; the draft is the source, so a new key cannot post it twice);
2. in full-capture mode with a bill reference, the capture (``references.capture_at_issue``):
   the bill identity's advisory lock, then FOR SHARE on the bill's documents, before any item
   or scope, since a reversal locks its document before its scopes (S04 gate, G04-04);
3. the item row FOR NO KEY UPDATE (S01's item lock): the item must still be at the version
   step 1 saw and active, so an issue never posts against a medicine whose identity changed
   since the clerk confirmed it (an item edit locks the row FOR UPDATE, which this waits for).
   Not FOR UPDATE: that would also conflict with the FOR KEY SHARE another stock writer's
   deferred foreign-key checks take on the item row at the end of its body, so the two
   deadlocked (review round 1). A pack version used is frozen by S01's ``freeze_conversion``,
   which takes the same FOR NO KEY UPDATE and no lock at all once the version is frozen;
4. the stock scope (item, pharmacy) FOR UPDATE, before reading any balance: every stock writer
   takes this lock first, so the FEFO choice reads quantities no one else is changing (the
   race tests and their lock-removal experiments attribute this to the scope lock alone);
5. FEFO: usable batches at the pharmacy by their last usable day (a month-only expiry ends
   the day before that month starts), then lot, then id; quantity is taken from the first
   until the request is met. An explicit batch replaces FEFO only for a usable batch that holds
   the whole quantity: an expired, held, unverified or quarantined batch is BATCH_NOT_USABLE
   whatever the reason. Held stock (HOLD location) is never issued;
6. through the stock ledger only, one issue movement per batch, consuming receipt layers FIFO
   within the batch (``ledger.post_lines``); no negative stock;
7. otherwise the pending reason is kept; then the draft is frozen as posted, and at commit the
   deferred checks see a posted dispensed issue behind any link.

Nothing here calls finance: an issue has no money effect and creates no patient account
receivable. A bill is never derived from stock, a discrepancy or a reversal.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, Final

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from clinic.catalogue.models import Item, UnitConversion
from clinic.catalogue.services import current_conversions, to_base_quantity
from clinic.identity import services as identity
from clinic.identity.permissions import Authority
from clinic.inventory import ledger
from clinic.inventory.models import Batch, Location, StockBalance
from clinic.inventory.services import batch_eligibility, pharmacy_location
from clinic.issuing import references
from clinic.issuing.models import (
    DEFAULT_MODE,
    MODE_NAMES,
    NON_SALE,
    PENDING_REASON_NAMES,
    PURPOSE_NAMES,
    IssueDraft,
    IssuingSettings,
)
from clinic.operations import cutoffs, drafts
from clinic.operations.kernel import (
    CommandContext,
    DocumentType,
    Outcome,
    Posting,
    register_document_type,
    run_command,
)
from clinic.shared.errors import ClinicError, ErrorCode
from clinic.shared.quantity import Quantity, exact_decimal, to_stored_scale

CREATE: Final = "issue.create"
POST: Final = "issue.post"
OPERATION: Final = "issue.post"
SOURCE_KIND: Final = "issuing.issue"
ISSUE = register_document_type(
    DocumentType("issue", "ISS", "stock", "stock.reverse", label="Issue")
)
SIX: Final = Decimal("0.000001")
TEXT_LIMIT: Final = 120
NOT_VISIBLE: Final = "You cannot perform or view this."


def _invalid(message: str, **field_errors: str) -> ClinicError:
    return ClinicError(
        ErrorCode.INVALID_VALUE,
        message,
        field_errors={key: [value] for key, value in field_errors.items()} or None,
    )


def _clean(text: str, limit: int = TEXT_LIMIT) -> str:
    return " ".join((text or "").split())[:limit]


def qty_text(quantity: Decimal) -> str:
    return str(Decimal(quantity).quantize(SIX))


# --- the bill mode: the medicine's own (S05, UI-66), else the clinic default --------------------


def current_mode() -> str:
    """The clinic default mode, for a medicine without a mode of its own."""
    row = IssuingSettings.objects.filter(pk=1).first()
    return row.default_mode if row is not None else DEFAULT_MODE


def item_mode(item: Item) -> str:
    """The medicine's configured bill mode (S05's per-item setting), or the clinic default when
    it has none: what S05 records on the medicine's next count (``reconciliation.modes.mode_for``
    is this rule)."""
    return item.reconciliation_mode or current_mode()


def posting_mode(item: Item) -> str:
    """The bill mode in force for the medicine's issues (G05-23, D04-32; root gate PQ-01): the
    mode recorded on its latest bounding count, which is the mode of the period that count
    opens, so a change on the item-mode page takes effect at the medicine's next count and each
    period keeps one mode (D05-16); before its first count, its configured mode. Read from S05's
    counts lazily, as S05 builds on S04."""
    from clinic.reconciliation.counts import bounding_counts

    recorded = (
        bounding_counts(item.pk).order_by("-observed_at", "-id").values_list("mode", flat=True)
    ).first()
    return recorded or item_mode(item)


def posting_mode_label(item: Item) -> tuple[str, str]:
    """``(label, mode)`` for the screens: whose mode an issue of the medicine posts under."""
    mode = posting_mode(item)
    from clinic.reconciliation.counts import bounding_counts

    if bounding_counts(item.pk).exists():
        return "Bill mode (current period of this medicine)", mode
    if item.reconciliation_mode:
        return "Bill mode (this medicine)", mode
    return "Bill mode (clinic default)", mode


def set_default_mode(authority: Authority, mode: str, *, expected_version: int) -> IssuingSettings:
    """Change the clinic default mode (``clinic.configure``; audited). Per-item modes changed at
    a count boundary are S05's (UI-66); this is the clinic default until then."""
    authority.require("clinic.configure")
    if mode not in MODE_NAMES:
        raise _invalid("Choose full capture or count-derived.", mode="Required.")
    with transaction.atomic():
        IssuingSettings.objects.bulk_create([IssuingSettings(pk=1)], ignore_conflicts=True)
        row = IssuingSettings.objects.select_for_update().get(pk=1)
        if row.version != expected_version:
            raise ClinicError(ErrorCode.VERSION_CONFLICT, "Someone else changed the mode.")
        before = row.default_mode
        row.default_mode = mode
        row.version += 1
        row.updated_by = authority.user
        row.updated_at = authority.at
        row.save()
        identity.record_event(
            "issuing.mode.set",
            actor=authority.user,
            detail={"from": before, "to": mode, "version": row.version},
            at=authority.at,
        )
    return row


# --- quantities and stock reads ---------------------------------------------------------------


def to_base(
    item: Item, conversion: UnitConversion | None, entered: object
) -> tuple[Decimal, Decimal]:
    """(entered, base) for ``entered`` units of ``conversion`` (or of the base unit); exact,
    positive, a whole number of the item's quantum, never rounded."""
    try:
        amount = to_stored_scale(exact_decimal(entered, what="Quantity"), what="Quantity")
    except ClinicError as error:
        raise ClinicError(
            error.code, error.message, field_errors={"quantity": [error.message]}
        ) from None
    if amount <= 0:
        raise _invalid("Enter a quantity greater than zero.", quantity="Must be positive.")
    if conversion is not None and conversion.pk not in {
        current.pk for current in current_conversions(item)
    }:
        # Only the pack version in effect today, as the form offers (S04 gate, G04-11).
        raise _invalid(
            "That pack version is not the item's current one.", quantity="Choose the unit again."
        )
    try:
        if conversion is None:
            base = Quantity.of(amount, item.base_unit).require_multiple_of(item.quantum).amount
        else:
            base = to_base_quantity(item, conversion, amount).amount
    except ClinicError as error:
        raise ClinicError(
            error.code, error.message, field_errors={"quantity": [error.message]}
        ) from None
    return amount, base


def last_usable_day(batch: Batch) -> date | None:
    """The last day a batch may be issued (``None``: never usable for want of an expiry)."""
    if batch.expiry_date is None:
        return None
    if batch.expiry_precision == "month":
        return batch.expiry_date - timedelta(days=1)
    return batch.expiry_date


def fefo_key(batch: Batch) -> tuple[date, str, str]:
    """First expiry, first out: the last usable day, then the lot, then the id."""
    return (last_usable_day(batch) or date.max, batch.lot_key, str(batch.pk))


@dataclass(frozen=True, slots=True)
class BatchStock:
    batch: Batch
    quantity: Decimal
    usable: bool
    reason: str


def item_stock(item: Item, location: Location, on: date) -> list[BatchStock]:
    """Every batch of ``item`` holding stock at ``location``, in FEFO order, with eligibility."""
    rows = StockBalance.objects.filter(
        batch__item=item, location=location, quantity__gt=0
    ).select_related("batch", "batch__item")
    stock = []
    for row in rows:
        eligibility = batch_eligibility(row.batch, on=on)
        stock.append(BatchStock(row.batch, row.quantity, eligibility.usable, eligibility.reason))
    return sorted(stock, key=lambda entry: fefo_key(entry.batch))


def available(stock: list[BatchStock]) -> Decimal:
    return sum((entry.quantity for entry in stock if entry.usable), Decimal(0))


def on_hand(item: Item) -> Decimal:
    """Everything recorded for the item at every location, usable or not."""
    total = StockBalance.objects.filter(batch__item=item).aggregate(total=Sum("quantity"))["total"]
    return total or Decimal(0)


def fefo_suggestion(stock: list[BatchStock]) -> Batch | None:
    return next((entry.batch for entry in stock if entry.usable), None)


def _insufficient(item: Item, have: Decimal) -> ClinicError:
    return ClinicError(
        ErrorCode.INSUFFICIENT_STOCK,
        "Available quantity changed; review this line.",
        field_errors={"quantity": [f"Only {qty_text(have)} {item.base_unit} available now."]},
        suggested_next_action="Refresh the batch quantities; the medicine is not switched.",
    )


def _not_usable(reason: str) -> ClinicError:
    return ClinicError(
        ErrorCode.BATCH_NOT_USABLE,
        f"This batch cannot be issued: {reason}.",
        field_errors={"batch": [f"Not usable: {reason}."]},
        suggested_next_action="Use the suggested batch; held stock is reviewed, not issued.",
    )


def plan(
    item: Item, stock: list[BatchStock], quantity: Decimal, chosen: Batch | None, *, on: date
) -> list[tuple[Batch, Decimal]]:
    """Which batches give ``quantity``: FEFO across usable batches, or the chosen batch alone.

    The chosen batch never beats an expiry or hold prohibition, and must hold the whole
    quantity (an override is one batch the clerk took from the shelf).
    """
    if chosen is not None:
        eligibility = batch_eligibility(chosen, on=on)
        if chosen.item_id != item.pk:
            raise _invalid("That batch belongs to another item.", batch="Choose this item's batch.")
        if not eligibility.usable:
            raise _not_usable(eligibility.reason)
        held = next((entry.quantity for entry in stock if entry.batch.pk == chosen.pk), Decimal(0))
        if held < quantity:
            raise _insufficient(item, held)
        return [(chosen, quantity)]
    taken: list[tuple[Batch, Decimal]] = []
    left = quantity
    for entry in stock:
        if left == 0:
            break
        if not entry.usable:
            continue
        part = min(entry.quantity, left)
        taken.append((entry.batch, part))
        left -= part
    if left > 0:
        raise _insufficient(item, available(stock))
    return taken


# --- the draft --------------------------------------------------------------------------------


def _usable_location() -> Location:
    location = pharmacy_location()
    if location is None:
        raise ClinicError(
            ErrorCode.INVALID_VALUE,
            "No usable pharmacy location is configured; nothing can be issued.",
            suggested_next_action="Configure the pharmacy location in Settings first.",
        )
    return location


def _check_step1(
    authority: Authority,
    item: Item,
    conversion: UnitConversion | None,
    quantity: object,
    batch: Batch | None,
    override_reason: str,
) -> tuple[Decimal, Decimal, str]:
    if not item.is_active:
        raise _invalid("That item is inactive.", item="Choose an active item.")
    if conversion is not None and conversion.item_id != item.pk:
        raise _invalid("That pack belongs to another item.", quantity="Choose this item's pack.")
    entered, base = to_base(item, conversion, quantity)
    reason = _clean(override_reason)
    if batch is None and reason:
        raise _invalid(
            "An override reason is only for a batch other than the suggestion.",
            override_reason="Leave empty for the suggested batch.",
        )
    if batch is not None:
        if batch.item_id != item.pk:
            raise _invalid("That batch belongs to another item.", batch="Choose this item's batch.")
        eligibility = batch_eligibility(batch, on=timezone.localdate(authority.at))
        if not eligibility.usable:
            raise _not_usable(eligibility.reason)
        if not reason:
            raise _invalid(
                "Say why you chose this batch instead of the suggestion.",
                override_reason="Required when the batch is changed.",
            )
    return entered, base, reason


def start(
    authority: Authority,
    *,
    item: Item,
    conversion: UnitConversion | None,
    quantity: object,
    batch: Batch | None = None,
    override_reason: str = "",
) -> IssueDraft:
    """Save step 1 of a new issue (no stock effect)."""
    authority.require(CREATE)
    location = _usable_location()
    entered, base, reason = _check_step1(
        authority, item, conversion, quantity, batch, override_reason
    )
    with transaction.atomic():
        draft = IssueDraft.objects.create(
            created_by=references.actor(authority),
            created_at=authority.at,
            updated_at=authority.at,
            item=item,
            item_version=item.version,
            location=location,
            conversion=conversion,
            entered_quantity=entered,
            quantity_base=base,
            batch=batch,
            override_reason=reason,
        )
    return draft


def _own(authority: Authority, draft_id: object, version: int) -> IssueDraft:
    references.require_owner(IssueDraft, draft_id, authority.user)
    return drafts.lock_draft(IssueDraft, draft_id, version)


def edit_step1(
    authority: Authority,
    draft_id: object,
    version: int,
    *,
    item: Item,
    conversion: UnitConversion | None,
    quantity: object,
    batch: Batch | None = None,
    override_reason: str = "",
) -> IssueDraft:
    authority.require(CREATE)
    entered, base, reason = _check_step1(
        authority, item, conversion, quantity, batch, override_reason
    )
    with transaction.atomic():
        draft = _own(authority, draft_id, version)
        draft.item = item
        draft.item_version = item.version
        draft.conversion = conversion
        draft.entered_quantity = entered
        draft.quantity_base = base
        draft.batch = batch
        draft.override_reason = reason
        drafts.save_edit(
            draft,
            at=authority.at,
            fields=[
                "item",
                "item_version",
                "conversion",
                "entered_quantity",
                "quantity_base",
                "batch",
                "override_reason",
            ],
        )
    return draft


@dataclass(frozen=True, slots=True)
class Reference:
    """Step 2, checked: what the issue is for and how it is referenced."""

    purpose: str
    purpose_note: str
    bill_book: str
    bill_number: str
    pending_reason: str
    occurred_at: datetime


def check_reference(
    mode: str,
    *,
    purpose: str,
    purpose_note: str = "",
    bill_book: str = "",
    bill_number: str = "",
    pending_reason: str = "",
    occurred_at: datetime,
    now: datetime,
) -> Reference:
    """Validate step 2 against the mode. Non-sale use needs its purpose and takes the pending
    reason "non-sale use with purpose"; a dispensed issue needs a bill reference (full capture
    only) or one of the other fixed reasons; never both."""
    if purpose not in PURPOSE_NAMES:
        raise _invalid("Choose what the issue is for.", purpose="Required.")
    note = _clean(purpose_note)
    book = references.fitted(bill_book, 32, "bill_number", "bill book")
    number = references.fitted(bill_number, 32, "bill_number", "bill number")
    reason = pending_reason or ""
    if reason and reason not in PENDING_REASON_NAMES:
        raise _invalid("Choose one of the listed pending reasons.", pending_reason="Not listed.")
    if occurred_at.tzinfo is None:
        raise _invalid("The time needs a time zone.", occurred_at="Required.")
    if occurred_at > now:
        raise _invalid("The time it happened cannot be in the future.", occurred_at="Too late.")
    if purpose in NON_SALE:
        if not note:
            raise _invalid(
                "Say what the medicine was used for.", purpose_note="Required for non-sale use."
            )
        if book or number:
            raise _invalid("A non-sale use has no bill.", bill_number="Leave empty.")
        if reason not in ("", "non_sale"):
            raise _invalid(
                "A non-sale use is pending as non-sale use.", pending_reason="Not for non-sale."
            )
        return Reference(purpose, note, "", "", "non_sale", occurred_at)
    if reason == "non_sale":
        raise _invalid(
            "Non-sale use is a purpose; choose it as the purpose instead.",
            pending_reason="Not for a dispensed issue.",
        )
    if book or number:
        if mode != "full_capture":
            raise _invalid(
                "In count-derived mode bills are entered from the bill book, not at the counter.",
                bill_number="Choose a pending reason instead.",
            )
        if not (book and number):
            raise _invalid("Enter the bill book and the bill number.", bill_number="Both needed.")
        if reason:
            raise _invalid(
                "Give a bill reference or a pending reason, not both.",
                pending_reason="Leave empty when the bill is known.",
            )
        references.require_reference_text(book, number)
        return Reference(purpose, "", book, number, "", occurred_at)
    if not reason:
        raise _invalid(
            "Give the bill reference or say why it is pending.", pending_reason="Required."
        )
    return Reference(purpose, "", "", "", reason, occurred_at)


def save_reference(
    authority: Authority,
    draft_id: object,
    version: int,
    *,
    purpose: str,
    purpose_note: str = "",
    bill_book: str = "",
    bill_number: str = "",
    pending_reason: str = "",
    occurred_at: datetime,
) -> IssueDraft:
    """Save step 2 without posting ("Save draft"), checked against the medicine's mode."""
    authority.require(CREATE)
    with transaction.atomic():
        draft = _own(authority, draft_id, version)
        reference = check_reference(
            posting_mode(Item.objects.get(pk=draft.item_id)),
            purpose=purpose,
            purpose_note=purpose_note,
            bill_book=bill_book,
            bill_number=bill_number,
            pending_reason=pending_reason,
            occurred_at=occurred_at,
            now=authority.at,
        )
        _apply(draft, reference)
        drafts.save_edit(draft, at=authority.at, fields=list(_REFERENCE_FIELDS))
    return draft


_REFERENCE_FIELDS: Final = (
    "purpose",
    "purpose_note",
    "bill_book",
    "bill_number",
    "pending_reason",
    "occurred_at",
)


def _apply(draft: IssueDraft, reference: Reference) -> None:
    draft.purpose = reference.purpose
    draft.purpose_note = reference.purpose_note
    draft.bill_book = reference.bill_book
    draft.bill_number = reference.bill_number
    draft.pending_reason = reference.pending_reason
    draft.occurred_at = reference.occurred_at


def abandon(authority: Authority, draft_id: object, version: int, *, reason: str) -> IssueDraft:
    authority.require(CREATE)
    with transaction.atomic():
        draft = _own(authority, draft_id, version)
        drafts.abandon(draft, at=authority.at, reason=reason)
    return draft


# --- posting ----------------------------------------------------------------------------------


def _lock_item(draft: IssueDraft) -> Item:
    """S01's item lock, at the version step 1 saw, still active: FOR NO KEY UPDATE, which an
    item edit's FOR UPDATE excludes but another writer's foreign-key FOR KEY SHARE does not."""
    item = Item.objects.select_for_update(no_key=True).get(pk=draft.item_id)
    if item.version != draft.item_version or not item.is_active:
        raise ClinicError(
            ErrorCode.VERSION_CONFLICT,
            "The medicine's details changed after this issue was entered; nothing was posted.",
            suggested_next_action="Open step 1, check the item and save it again.",
        )
    return item


def _reference_text(draft: IssueDraft) -> str:
    if draft.bill_number:
        return f"bill {draft.bill_book} {draft.bill_number}"
    return f"pending: {draft.get_pending_reason_display()}"


def post(
    ctx: CommandContext,
    *,
    key: object,
    draft_id: uuid.UUID | str,
    version: int,
    purpose: str,
    purpose_note: str = "",
    bill_book: str = "",
    bill_number: str = "",
    pending_reason: str = "",
    occurred_at: datetime | None = None,
) -> Outcome:
    """Post the poster's own issue draft once; a replay under the same key returns the first
    result, a different body under it is IDEMPOTENCY_CONFLICT."""
    draft_uuid = uuid.UUID(str(draft_id))
    occurred = occurred_at or ctx.at
    payload = {
        "draft": draft_uuid,
        "version": version,
        "purpose": purpose,
        "purpose_note": _clean(purpose_note),
        "bill_book": _clean(bill_book, 32),
        "bill_number": _clean(bill_number, 32),
        "pending_reason": pending_reason or "",
        # As given, so that a resubmission without a time replays rather than conflicts.
        "occurred_at": occurred_at,
    }

    def body(posting: Posting) -> dict[str, Any]:
        references.require_owner(IssueDraft, draft_uuid, ctx.actor)
        draft = drafts.lock_draft(IssueDraft, draft_uuid, version)
        # The mode in force for the medicine, read before the locks (the capture below comes
        # first in the lock order) and checked again under the item and scope locks (G05-23,
        # D04-32).
        mode = posting_mode(Item.objects.get(pk=draft.item_id))
        reference = check_reference(
            mode,
            purpose=purpose,
            purpose_note=purpose_note,
            bill_book=bill_book,
            bill_number=bill_number,
            pending_reason=pending_reason,
            occurred_at=occurred,
            now=ctx.at,
        )
        location = Location.objects.get(pk=draft.location_id)
        if not (location.is_active and location.kind == "usable"):
            raise _invalid("Issues come from the active pharmacy location only.")
        document = posting.open_document(
            ISSUE,
            source_kind=SOURCE_KIND,
            source_id=draft.pk,
            occurred_at=reference.occurred_at,
            created_by=draft.created_by,
            reason=f"Issue for {dict(_PURPOSE_TEXT)[reference.purpose].lower()}",
        )
        link = None
        if reference.bill_number:
            # Documents tier, before the item and the scope: the capture's identity lock and its
            # FOR SHARE on the bill's documents come first, as a reversal locks its document
            # before any scope (S04 gate, G04-04). The link is checked against the posted issue
            # at commit (deferred), after the draft is marked posted below.
            link = references.capture_at_issue(
                posting,
                document,
                draft,
                book=reference.bill_book,
                number=reference.bill_number,
                bill_date=timezone.localdate(reference.occurred_at),
            )
        item = _lock_item(draft)
        conversion = (
            UnitConversion.objects.get(pk=draft.conversion_id) if draft.conversion_id else None
        )
        if conversion is not None and conversion.pk not in {
            c.pk for c in current_conversions(item, ctx.business_date)
        }:
            # A new pack version leaves the item's version as it was; with the item locked
            # (as ``add_pack_version`` locks it) the pack is still the one in effect (S04 gate
            # round 2, Y3).
            raise ClinicError(
                ErrorCode.VERSION_CONFLICT,
                "The pack size changed after this issue was entered; nothing was posted.",
                suggested_next_action="Open step 1, choose the unit again and save it.",
            )
        # Items tier: freezes the pack version used (its item is already locked above).
        ledger.lock_holdings(posting, [], [conversion] if conversion else [])
        # Stock tier, before any balance is read: the FEFO choice must see quantities no other
        # stock writer is changing (every writer locks the scope first).
        ledger.lock_scopes([(item.pk, location.pk)])
        if posting_mode(item) != mode:
            # What changes the mode in force takes one of the locks held now: S05's mode change
            # (before a first count) locks the item FOR UPDATE, which the item lock above waits
            # for; a count's save or set-aside, which starts the next period, locks the item's
            # scopes. A change committed while this issue waited is seen here, and the issue is
            # refused rather than posted under the old mode (root gate PQ-01).
            raise ClinicError(
                ErrorCode.VERSION_CONFLICT,
                "The medicine's bill mode changed while this issue was being posted; nothing "
                "was posted.",
                suggested_next_action="Open step 2, check the bill reference and post again.",
            )
        # Under the scope lock, which S10 posts an opening under: an issue that happened, or
        # was entered, before the medicine's opening count is already in it (G10-20, D04-31).
        cutoffs.refuse_stock_before_opening(
            item.pk, event_at=reference.occurred_at, dates=[document.posting_date],
            drafted_at=draft.created_at, field="occurred_at",
        )  # fmt: skip
        stock = item_stock(item, location, ctx.business_date)
        chosen = Batch.objects.get(pk=draft.batch_id) if draft.batch_id else None
        taken = plan(item, stock, draft.quantity_base, chosen, on=ctx.business_date)
        single = len(taken) == 1
        movements = ledger.post_lines(
            posting,
            document,
            [
                ledger.StockLine(
                    line_no=number,
                    kind="issue",
                    batch=batch,
                    location=location,
                    delta=-part,
                    entered_quantity=draft.entered_quantity if single else None,
                    conversion=conversion if single else None,
                    reason="override" if chosen is not None else "fefo",
                )
                for number, (batch, part) in enumerate(taken, start=1)
            ],
        )
        _apply(draft, reference)
        draft.posted_mode = mode
        draft.save(update_fields=[*_REFERENCE_FIELDS, "posted_mode"])
        posting.checkpoint("after_references")
        drafts.mark_posted(draft, document, at=ctx.at)
        after = available(item_stock(item, location, ctx.business_date))
        return {
            "item": item.sku,
            "unit": item.base_unit,
            "quantity_base": qty_text(draft.quantity_base),
            "batches": [
                {"lot": batch.lot or "(no lot)", "quantity": qty_text(part)}
                for batch, part in taken
            ],
            "batch_choice": "override" if chosen is not None else "fefo",
            "movements": len(movements),
            "available_after": qty_text(after),
            "reference_state": "linked" if link is not None else "pending",
            "reference": _reference_text(draft),
            "mode": mode,
            "financial_effect": "none",
            "patient_receivable": "none",
        }

    return run_command(
        ctx,
        operation=OPERATION,
        key=key,
        payload=payload,
        capabilities=(POST,),
        classification="stock",
        body=body,
    )


_PURPOSE_TEXT: Final = (
    ("dispense", "Counter issue"),
    ("clinic_use", "Non-sale use"),
    ("other_approved", "Other approved use"),
)
