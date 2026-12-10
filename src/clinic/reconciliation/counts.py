"""Counts: rolling scope gates, explicit observations and the observed cutoff (S05; T06, T19).

Data model, "Counts and movement timing" (PROPOSED), as built:

- **Start** (``count.capture``): one medicine at every active location (usable and HOLD). In
  one transaction the item's stock scopes are locked in the ledger's sorted order (a scope
  already gated is COUNT_IN_PROGRESS), the gate is set on each, and the committed balances and
  scope sequences are snapshotted: the cutoff. From then on every stock writer, which locks the
  scope first (``inventory.ledger.lock_scopes``), gets COUNT_IN_PROGRESS for that item.
- **Observe** (``count.capture``): per batch and location, an observed quantity (blank is
  uncounted, zero is counted zero) with how it was obtained, counted by or reported by a named
  person. A batch the snapshot did not list may be added as found stock with its observation.
- **Save** (kernel command ``count.save``, ``CNT`` document, ``count.capture``): the draft
  becomes the immutable observation and the gates are released, so later movements post again.
  Nothing about stock changes: a difference is corrected by a separate adjustment.
- **Cancel** (``count.capture``, with a reason): releases the gates; a gate never expires on its
  own (the Counts list shows its age; 10 and 30 minutes are the proposed warning thresholds).

A movement posted after the cutoff whose event happened before the observation (a late paper
entry, a backdated issue, the reversal of an earlier document) makes the count **stale**: the
physical event may or may not have been counted, so the difference is not applied until a
recount (COUNT_STALE). Staleness is derived, never stored, so it shows wherever the count does,
and it never clears: a recount closes a new period but leaves the stale count and the periods
on either side of it Incomplete. Set a stale count aside *before* recounting (only the item's
latest count can be set aside); accepting a late entry explicitly is an owner question.

A movement posted after the cutoff from an issue, adjustment or delivery-check draft created at
or before the observation also makes the count stale, whatever event time its document records
(gate G05-01, round 2): the stock may have left or reached the shelf when the draft was made,
and S03 and S04 post their drafts with their own event times (a delivery check at its save, an
issue at the time entered, by default the posting time).

A count's differences are applied only while it is the item's latest count, no count of the
item is open, and no issue, adjustment or delivery-check draft of the item made at or before
the observation, or dated before it, is unposted (RECONCILIATION_INCOMPLETE): such a draft may
already have changed the shelf. All three are checked again under the scope locks
(``require_current``). A draft left open for a long time therefore makes every count observed
since its creation stale once it is posted; abandoning it and drafting again is the clean way
out.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Final

from django.db import IntegrityError, transaction
from django.db.models import Max, Q, QuerySet

from clinic.catalogue.models import Item
from clinic.identity.models import User
from clinic.identity.permissions import Authority
from clinic.inventory import ledger
from clinic.inventory.models import Batch, Location, StockBalance, StockMovement, StockScope
from clinic.issuing.models import IssueDraft
from clinic.operations import cutoffs as opening_cutoffs
from clinic.operations import drafts, faults
from clinic.operations.kernel import (
    CommandContext,
    DocumentType,
    Outcome,
    Posting,
    advisory_xact_lock,
    parse_key,
    register_document_type,
    run_command,
)
from clinic.operations.models import AuditEvent
from clinic.purchasing.models import DeliveryCheck, DeliveryCheckLine
from clinic.reconciliation import followups
from clinic.reconciliation.models import (
    METHOD_NAMES,
    AdjustmentDraft,
    Count,
    CountLine,
    CountScope,
)
from clinic.reconciliation.modes import mode_for
from clinic.shared.errors import ClinicError, ErrorCode
from clinic.shared.quantity import Quantity

CAPTURE: Final = "count.capture"
SAVE_OPERATION: Final = "count.save"
SOURCE_KIND: Final = "reconciliation.count"
COUNT = register_document_type(DocumentType("count", "CNT", "stock", None, label="Count"))
# Namespace of the advisory lock that serializes one "Start count" key.
_START_LOCK_NAMESPACE: Final = 2051
WARN_AFTER: Final = timedelta(minutes=10)
ESCALATE_AFTER: Final = timedelta(minutes=30)
NAME_LIMIT: Final = 80


def _invalid(message: str, **field_errors: str) -> ClinicError:
    return ClinicError(
        ErrorCode.INVALID_VALUE,
        message,
        field_errors={key: [value] for key, value in field_errors.items()} or None,
    )


def _actor(authority: Authority) -> User:
    if authority.user is None or not authority.authenticated:
        raise ClinicError(ErrorCode.AUTH_EXPIRED, "Sign in again to continue.")
    return authority.user


def _audit(authority: Authority, action: str, count: Count, **change: Any) -> None:
    AuditEvent.objects.create(
        at=authority.at,
        action=action,
        outcome="ok",
        classification="stock",
        actor=_actor(authority),
        change={"count": str(count.pk), "item": str(count.item_id), **change},
    )


def count_locations() -> list[Location]:
    """Every active location: the usable pharmacy and HOLD (a count includes held stock)."""
    return list(Location.objects.filter(is_active=True).order_by("kind", "code_key"))


def _sorted_scope_ids(count: Count) -> list[uuid.UUID]:
    """The count's scopes in the ledger's lock order: (item, location) as text."""
    rows = CountScope.objects.filter(count=count).values_list("scope_id", "location_id")
    return [scope for scope, _ in sorted(rows, key=lambda row: str(row[1]))]


def lock_count_scopes(count: Count) -> list[StockScope]:
    """Lock the count's scopes FOR UPDATE in the ledger's order without the gate check (the
    gate is this count's own)."""
    locked = [
        StockScope.objects.select_for_update().get(pk=scope_id)
        for scope_id in _sorted_scope_ids(count)
    ]
    for scope in locked:
        if scope.gate_reference != count.pk:
            raise RuntimeError(f"Scope {scope.pk} is not gated by count {count.pk}.")
    return locked


# --- start --------------------------------------------------------------------------------------


def _lock_start_key(key: uuid.UUID) -> None:
    # One 64-bit key (kernel follow-up, G02-20; was a 32-bit hashtext).
    advisory_xact_lock(_START_LOCK_NAMESPACE, str(key))


def start(authority: Authority, *, item: Item, key: object) -> Count:
    """Gate every scope of ``item`` and snapshot the book at the cutoff. A repeated press with
    the same key returns the same count; another person's key, or the key of another item's
    count, is IDEMPOTENCY_CONFLICT."""
    authority.require(CAPTURE)
    user = _actor(authority)
    start_key = parse_key(key)
    if not item.is_active:
        raise _invalid("That item is inactive.", item="Choose an active item.")
    locations = count_locations()
    if not locations:
        raise _invalid("No active location is configured; nothing can be counted.")
    with transaction.atomic():
        _lock_start_key(start_key)
        existing = Count.objects.filter(start_key=start_key).first()
        if existing is not None:
            if existing.created_by_id != user.pk or existing.item_id != item.pk:
                raise ClinicError(
                    ErrorCode.IDEMPOTENCY_CONFLICT,
                    "This key was already used for another count.",
                    suggested_next_action="Start the count again from the Counts screen.",
                )
            return existing
        # Stock tier: the scopes in the ledger's sorted order; a gate already set (another
        # count of this item) is COUNT_IN_PROGRESS, and a writer holding a scope finishes first.
        scopes = ledger.lock_scopes((item.pk, location.pk) for location in locations)
        # A medicine a waiting stock import opens is not counted: the import would refuse it
        # (its opening count must be the first), round 3, GD-03.
        opening_cutoffs.refuse_while_pending(item.pk, field="item")
        try:
            with transaction.atomic():
                count = Count.objects.create(
                    item=item,
                    created_by=user,
                    created_at=authority.at,
                    updated_at=authority.at,
                    started_at=authority.at,
                    start_key=start_key,
                )
        except IntegrityError:
            raise ClinicError(
                ErrorCode.COUNT_IN_PROGRESS,
                "This item is already being counted.",
                suggested_next_action="Open the count in progress or ask for it to be released.",
            ) from None
        faults.checkpoint("count.after_count")
        by_location = {str(location.pk): location for location in locations}
        cutoffs = [(by_location[str(key[1])], scope) for key, scope in scopes.items()]
        ledger.set_gate(scopes.values(), count.pk, at=authority.at)
        faults.checkpoint("count.after_gate")
        CountScope.objects.bulk_create(
            [
                CountScope(
                    count=count,
                    scope=scope,
                    location=location,
                    cutoff_sequence=scope.last_sequence,
                )
                for location, scope in cutoffs
            ]
        )
        balances = (
            StockBalance.objects.filter(
                scope__in=[scope.pk for scope in scopes.values()], quantity__gt=0
            )
            .select_related("batch", "location")
            .order_by("location__kind", "batch__expiry_date", "batch__lot_key", "batch_id")
        )
        CountLine.objects.bulk_create(
            [
                CountLine(
                    count=count,
                    line_no=number,
                    batch=balance.batch,
                    location=balance.location,
                    book_quantity=balance.quantity,
                )
                for number, balance in enumerate(balances, start=1)
            ]
        )
        faults.checkpoint("count.after_snapshot")
        _audit(authority, "reconciliation.count.start", count, lines=count.lines.count())
    return count


# --- observations -------------------------------------------------------------------------------


def _observed(item: Item, value: object) -> Decimal:
    amount = Quantity.of(value, item.base_unit).require_multiple_of(item.quantum).amount
    if amount < 0:
        raise _invalid("A count cannot be negative.", observed="Zero or more.")
    return amount


def record_observation(
    authority: Authority,
    count_id: object,
    version: int,
    *,
    batch: Batch,
    location: Location,
    observed: object | None,
    method: str = "",
    observer_name: str = "",
) -> CountLine:
    """Enter (or clear) one batch's observation while the count is in progress.

    ``observed`` None or "" is uncounted (blank, never zero); "0" is counted zero. A batch the
    snapshot did not list is added as found stock and must carry an observation.
    """
    authority.require(CAPTURE)
    user = _actor(authority)
    blank = observed is None or (isinstance(observed, str) and not observed.strip())
    name = " ".join((observer_name or "").split())
    if not blank:
        if method not in METHOD_NAMES:
            raise _invalid("Say whether you counted it or someone reported it.", method="Required.")
        if not name:
            raise _invalid("Name the person who counted or reported it.", observer="Required.")
        if len(name) > NAME_LIMIT:
            raise _invalid(f"At most {NAME_LIMIT} characters.", observer="Too long.")
    with transaction.atomic():
        count = drafts.lock_draft(Count, count_id, version)
        if batch.item_id != count.item_id:
            raise _invalid("That batch belongs to another item.", batch="Choose this item's batch.")
        if not CountScope.objects.filter(count=count, location=location).exists():
            raise _invalid("That location is not part of this count.", batch="Choose again.")
        quantity = None if blank else _observed(count.item, observed)
        line = CountLine.objects.filter(count=count, batch=batch, location=location).first()
        if line is None:
            if quantity is None:
                raise _invalid(
                    "A batch the count did not list is added only with its observed quantity.",
                    observed="Enter the quantity found.",
                )
            last = count.lines.aggregate(top=Max("line_no"))["top"] or 0
            line = CountLine(
                count=count,
                line_no=last + 1,
                batch=batch,
                location=location,
                book_quantity=Decimal(0),
                in_snapshot=False,
            )
        elif quantity is None and not line.in_snapshot:
            raise _invalid("A found batch keeps its observed quantity.", observed="Required.")
        line.observed_quantity = quantity
        line.method = "" if quantity is None else method
        line.observer_name = "" if quantity is None else name
        line.entered_by = user
        line.entered_at = authority.at
        line.save()
        drafts.save_edit(count, at=authority.at, fields=[])
    return line


# --- save (the immutable observation) -----------------------------------------------------------


def save(
    ctx: CommandContext,
    *,
    key: object,
    count_id: uuid.UUID | str,
    version: int,
    observed_at: datetime | None = None,
) -> Outcome:
    """Save the observations once as a ``CNT`` document and release the gates.

    ``observed_at`` defaults to the save. Only S10's opening count passes one: the end of its
    cutoff day, which the import posts after (G10-20, GC-01); it may not be later than now."""
    count_uuid = uuid.UUID(str(count_id))
    if observed_at is not None and observed_at > ctx.at:
        raise ClinicError(ErrorCode.INVALID_VALUE, "A count cannot be observed in the future.")

    def body(posting: Posting) -> dict[str, Any]:
        # Documents tier: the count row, then the document header.
        count = drafts.lock_draft(Count, count_uuid, version)
        item = Item.objects.get(pk=count.item_id)
        document = posting.open_document(
            COUNT,
            source_kind=SOURCE_KIND,
            source_id=count.pk,
            occurred_at=observed_at,
            reason=f"Count of {item}"[:300],
        )
        # Stock tier: release this count's gates in the ledger's order.
        scopes = lock_count_scopes(count)
        # Started before the import was submitted, saved after: held too (GD-03).
        opening_cutoffs.refuse_while_pending(count.item_id, field="count")
        ledger.release_gate(scopes, count.pk)
        posting.checkpoint("count.after_release")
        count.observed_at = observed_at or ctx.at
        count.mode = mode_for(item)
        count.save(update_fields=["observed_at", "mode"])
        drafts.mark_posted(count, document, at=ctx.at)
        lines = list(count.lines.all())
        result: dict[str, Any] = {
            "item": item.sku,
            "lines": len(lines),
            "uncounted": sum(1 for line in lines if line.observed_quantity is None),
            "mode": count.mode,
            "stock_effect": "none",
        }
        result.update(followups.after_count_saved(posting, count, document))
        posting.checkpoint("count.after_followups")
        return result

    return run_command(
        ctx,
        operation=SAVE_OPERATION,
        key=key,
        # The observation joins the payload only when S10 passes it, so a key recorded
        # before it existed replays unchanged (round 3, GD-08).
        payload={"count": count_uuid, "version": version}
        | ({"observed_at": observed_at.isoformat()} if observed_at else {}),
        capabilities=(CAPTURE,),
        classification="stock",
        body=body,
    )


def cancel(authority: Authority, count_id: object, version: int, *, reason: str) -> Count:
    """Release the gates of a count in progress and keep it, abandoned, with the reason."""
    authority.require(CAPTURE)
    _actor(authority)
    with transaction.atomic():
        count = drafts.lock_draft(Count, count_id, version)
        scopes = lock_count_scopes(count)
        ledger.release_gate(scopes, count.pk)
        faults.checkpoint("count.after_release")
        drafts.abandon(count, at=authority.at, reason=reason)
        _audit(authority, "reconciliation.count.cancel", count, reason=count.abandon_reason)
    return count


# --- reading ------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class LaterMovement:
    movement: StockMovement
    event_at: datetime
    # When the draft that posted it (or the original it reverses) was created, if any.
    drafted_at: datetime | None
    # Its event happened, or its draft was made, at or before the observation: the count is
    # stale. ``why`` says which, for the review page.
    late: bool
    why: str


def _event_time(movement: StockMovement) -> datetime:
    """When the physical event happened: a reversal undoes its original's event."""
    document = movement.document
    original = document.reversal_of
    return original.occurred_at if original is not None else document.occurred_at


def _event_document(movement: StockMovement) -> uuid.UUID:
    document = movement.document
    return document.reversal_of_id or document.pk


DRAFT_MODELS: Final = (IssueDraft, AdjustmentDraft, DeliveryCheck)


def drafted_at(document_ids: set[uuid.UUID]) -> dict[uuid.UUID, datetime]:
    """When the issue, adjustment or delivery-check draft that posted each document was made."""
    found: dict[uuid.UUID, datetime] = {}
    if not document_ids:
        return found
    for model in DRAFT_MODELS:
        rows = model.objects.filter(posted_document_id__in=document_ids).values_list(
            "posted_document_id", "created_at"
        )
        found.update(rows)
    return found


def movements_after(count: Count) -> QuerySet[StockMovement]:
    """Movements of the count's scopes posted after its cutoff, in posting order."""
    condition = Q(pk__in=[])
    for row in CountScope.objects.filter(count=count):
        condition |= Q(scope_id=row.scope_id, sequence__gt=row.cutoff_sequence)
    return (
        StockMovement.objects.filter(condition)
        .select_related("document", "document__reversal_of", "batch", "location")
        .order_by("posted_at", "scope_id", "sequence")
    )


def later_movements(count: Count) -> list[LaterMovement]:
    observed = count.observed_at
    movements = list(movements_after(count))
    drafted = drafted_at({_event_document(movement) for movement in movements})
    rows = []
    for movement in movements:
        event = _event_time(movement)
        made = drafted.get(_event_document(movement))
        why = ""
        if observed is not None and event < observed:
            why = "happened before the count"
        elif observed is not None and made is not None and made <= observed:
            why = "drafted before the count"
        rows.append(LaterMovement(movement, event, made, bool(why), why))
    return rows


def is_stale(count: Count) -> bool:
    return count.status == "posted" and any(row.late for row in later_movements(count))


def require_fresh(count: Count) -> None:
    if is_stale(count):
        raise ClinicError(
            ErrorCode.COUNT_STALE,
            "A late record may affect this observation.",
            suggested_next_action="Review the late records and count again; nothing was posted.",
        )


def bounding_counts(item_id: uuid.UUID | str) -> QuerySet[Count]:
    """The item's observed counts that bound periods (not set aside), oldest first."""
    return Count.objects.filter(item_id=item_id, status="posted", set_aside__isnull=True).order_by(
        "observed_at", "id"
    )


def superseded(count: Count) -> bool:
    """A later bounding count of the item exists: this count's differences are no longer
    applied on their own (the later count's difference already includes them)."""
    return (
        bounding_counts(count.item_id)
        .filter(
            Q(observed_at__gt=count.observed_at) | Q(observed_at=count.observed_at, id__gt=count.pk)
        )
        .exists()
    )


def open_drafts(item_id: uuid.UUID | str, observed: datetime | None) -> list[str]:
    """Unposted issue, adjustment and delivery-check drafts of the item made at or before
    ``observed``, or dated before it (an issue's entered time, a delivery check's save time):
    each may already have moved stock on the shelf (gate G05-01)."""
    reasons: list[str] = []
    issues = IssueDraft.objects.filter(
        Q(created_at__lte=observed) | Q(occurred_at__lt=observed),
        item_id=item_id,
        status="draft",
    ).count()
    if issues:
        reasons.append(f"{issues} unposted issue draft(s) of this medicine")
    removals = AdjustmentDraft.objects.filter(
        batch__item_id=item_id, status="draft", created_at__lte=observed
    ).count()
    if removals:
        reasons.append(f"{removals} unposted adjustment draft(s) of this medicine")
    receipts = (
        DeliveryCheckLine.objects.filter(
            Q(check_document__created_at__lte=observed)
            | Q(check_document__submitted_at__lt=observed),
            item_id=item_id,
            check_document__status="draft",
        )
        .values("check_document_id")
        .distinct()
        .count()
    )
    if receipts:
        reasons.append(f"{receipts} unposted delivery check(s) with this medicine")
    return reasons


def require_current(count: Count) -> None:
    """Called with the item's scopes locked (gate G05-01, G05-02): the count is still the
    item's latest and no draft made before its observation is unposted. The scope locks make
    a later count's start wait (it locks the same rows), and a draft's posting has either
    finished (making this count stale) or waits."""
    if superseded(count):
        raise ClinicError(
            ErrorCode.INVALID_VALUE,
            "A later count of this medicine supersedes this one; its difference already "
            "includes this count's.",
        )
    reasons = open_drafts(count.item_id, count.observed_at)
    if reasons:
        raise ClinicError(
            ErrorCode.RECONCILIATION_INCOMPLETE,
            "Drafts made before this count are not posted: " + "; ".join(reasons) + ".",
            suggested_next_action=(
                "Post or abandon them; posting one makes the count stale, so count again."
            ),
        )


def gate_age(count: Count, at: datetime) -> str:
    """ "" while young, "warn" after 10 minutes, "escalate" after 30 (PROPOSED thresholds)."""
    if count.status != "draft":
        return ""
    age = at - count.started_at
    if age >= ESCALATE_AFTER:
        return "escalate"
    return "warn" if age >= WARN_AFTER else ""


def line_delta(line: CountLine) -> Decimal | None:
    """Observed minus book at the cutoff (None while uncounted)."""
    if line.observed_quantity is None:
        return None
    return line.observed_quantity - line.book_quantity
