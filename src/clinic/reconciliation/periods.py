"""Per-medicine period reconciliation (A15, PROPOSED; S05; T06 with REC-01 to REC-07).

A period runs from one observed count of a medicine to the next (not a calendar week). It is
created when the closing count is saved and its figures are computed on read from immutable
facts: the two counts' observations and cutoffs, the movements between the cutoffs, and the
bill lines assigned to it. Quantities are base units over every batch and location.

- O opening: the opening count's observations (not the book). C closing: the closing count's.
- R receipts (and opening stock), D returns dispatched, A typed adjustments outside a count
  (expiry disposal, damage after acceptance, other approved), I posted issues split into
  with a bill reference, pending with a reason, and N non-sale use. Movements count by the
  scope sequence window (opening cutoff, closing cutoff]; a reversal counts as its original's
  kind. A count's own corrections and count-derived usage are not period movements: they
  belong to the count that opens the period. Transfers move nothing between items.
- E = O + R - D - A - I; V = C - E; U = O + R - D - A - C; Bq = ordinary bill lines dated
  strictly between the two count days plus the count-day lines the reviewer assigned to this
  period; M = U - N - Bq. Missing-medicine lines are never in Bq (they belong to cases).
- Outcome: Found stock (U < 0), Stock variance (full capture, V != 0), Unbilled usage (M > 0),
  Bills exceed implied usage (M < 0), else Quantities agree. "Agree" means the numbers match,
  not that any record is verified.
- Incomplete while a counted batch is uncounted, a count-day bill line is unassigned, an issue,
  adjustment or receipt draft of the item made before the closing observation is unposted, or
  the closing count is stale. A reviewed period becomes stale when a later fact changes it.

Commands (``reconciliation.review``): assign a boundary line (``BLA``), acknowledge (``RCN``,
reversible to reopen), post count-derived usage (an ``ADJ`` of the closing count), set aside a
count. Nothing here creates a bill, cash, payable or pay record.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Final

from django.db import transaction
from django.db.models import Q, QuerySet
from django.utils import timezone

from clinic.identity.models import User
from clinic.identity.permissions import Authority
from clinic.inventory import ledger
from clinic.inventory.models import StockMovement
from clinic.issuing import references
from clinic.issuing.models import NON_SALE, BillLine, IssueDraft
from clinic.operations import faults
from clinic.operations.cutoffs import end_of_day
from clinic.operations.kernel import (
    CommandContext,
    DocumentType,
    Outcome,
    Posting,
    register_document_type,
    run_command,
)
from clinic.operations.models import AuditEvent, PostedDocument
from clinic.reconciliation import adjustments, counts, followups
from clinic.reconciliation.models import (
    COUNT_REASON_NAMES,
    BoundaryAssignment,
    Count,
    CountLine,
    CountScope,
    CountSetAside,
    PeriodReview,
    ReconciliationPeriod,
)
from clinic.shared.errors import ClinicError, ErrorCode

REVIEW_CAPABILITY: Final = "reconciliation.review"
ASSIGN_OPERATION: Final = "reconciliation.assign_boundary"
ACKNOWLEDGE_OPERATION: Final = "reconciliation.acknowledge"
USAGE_OPERATION: Final = "reconciliation.post_usage"
ASSIGNMENT_SOURCE: Final = "reconciliation.boundary"
REVIEW_SOURCE: Final = "reconciliation.period_review"
ASSIGNMENT = register_document_type(
    DocumentType("boundary_assignment", "BLA", "stock", None, label="Boundary bill line")
)
REVIEW = register_document_type(
    DocumentType("period_review", "RCN", "stock", REVIEW_CAPABILITY, label="Period review")
)
NOTE_LIMIT: Final = 200
OUTCOMES: Final = {
    "found_stock": "Found stock",
    "stock_variance": "Stock variance",
    "unbilled_usage": "Unbilled usage",
    "bills_exceed": "Bills exceed implied usage",
    "agree": "Quantities agree",
}
STATES: Final = {
    "incomplete": "Incomplete",
    "review": "Ready for review",
    "acknowledged": "Acknowledged",
    "posted": "Posted",
    "stale": "Stale: changed after review",
    "set_aside": "Set aside",
}
ZERO: Final = Decimal(0)


def _invalid(message: str, **field_errors: str) -> ClinicError:
    return ClinicError(
        ErrorCode.INVALID_VALUE,
        message,
        field_errors={key: [value] for key, value in field_errors.items()} or None,
    )


def plain(value: Decimal) -> str:
    """A quantity as written by hand: 6, not 6.000000."""
    return f"{value.normalize():f}" if value else "0"


def count_day(count: Count) -> date:
    if count.observed_at is None:
        raise RuntimeError("Only an observed count has a day.")
    return timezone.localdate(count.observed_at)


def ends_its_day(count: Count) -> bool:
    """Whether the count is observed at the last instant of its day (S10's opening count, the
    shelf at the end of its cutoff day; G10-20, GC-01): nothing of that day is after it, so a
    bill line dated that day is before it and is never a boundary line (round 2, RR-1)."""
    return count.observed_at is not None and count.observed_at == end_of_day(count_day(count))


# --- finding periods --------------------------------------------------------------------------


bounding_counts = counts.bounding_counts
superseded = counts.superseded


def latest_count(item_id: uuid.UUID | str) -> Count | None:
    return bounding_counts(item_id).order_by("-observed_at", "-id").first()


def open_period(count: Count, at: datetime) -> ReconciliationPeriod | None:
    """Called by ``count.save``: the period from the item's previous bounding count to this one
    (none for the item's first count). The mode is the one recorded on the opening count."""
    previous = (
        bounding_counts(count.item_id).exclude(pk=count.pk).order_by("-observed_at", "-id").first()
    )
    if previous is None:
        return None
    return ReconciliationPeriod.objects.create(
        item_id=count.item_id,
        opening_count=previous,
        closing_count=count,
        mode=previous.mode,
        created_at=at,
    )


def period_of(count: Count) -> ReconciliationPeriod | None:
    return ReconciliationPeriod.objects.filter(closing_count=count).first()


# --- the read model ---------------------------------------------------------------------------


@dataclass(slots=True)
class Figures:
    opening: Decimal = ZERO
    receipts: Decimal = ZERO
    returns: Decimal = ZERO
    adjustments: Decimal = ZERO
    issues_referenced: Decimal = ZERO
    issues_pending: Decimal = ZERO
    non_sale: Decimal = ZERO
    closing: Decimal = ZERO
    billed: Decimal = ZERO
    # The book at the closing cutoff, and the closing count's difference from it.
    closing_book: Decimal = ZERO

    @property
    def issues(self) -> Decimal:
        return self.issues_referenced + self.issues_pending + self.non_sale

    @property
    def sale_issues(self) -> Decimal:
        return self.issues_referenced + self.issues_pending

    @property
    def expected(self) -> Decimal:
        return self.opening + self.receipts - self.returns - self.adjustments - self.issues

    @property
    def variance(self) -> Decimal:
        return self.closing - self.expected

    @property
    def usage(self) -> Decimal:
        return self.opening + self.receipts - self.returns - self.adjustments - self.closing

    @property
    def unmatched(self) -> Decimal:
        return self.usage - self.non_sale - self.billed

    @property
    def count_delta(self) -> Decimal:
        return self.closing - self.closing_book

    def as_dict(self) -> dict[str, str]:
        names = (
            "opening receipts returns adjustments issues_referenced issues_pending non_sale "
            "issues expected closing variance usage billed unmatched closing_book count_delta"
        )
        return {name: str(getattr(self, name)) for name in names.split()}


@dataclass(slots=True)
class Reconciliation:
    period: ReconciliationPeriod
    figures: Figures
    outcome: str
    incomplete: list[str] = field(default_factory=list)
    state: str = "review"
    bill_lines: list[BillLine] = field(default_factory=list)
    boundary_open: list[BillLine] = field(default_factory=list)
    movements: list[StockMovement] = field(default_factory=list)
    reviews: list[PeriodReview] = field(default_factory=list)
    applied: PostedDocument | None = None

    @property
    def is_complete(self) -> bool:
        return not self.incomplete

    @property
    def outcome_label(self) -> str:
        return "Incomplete" if self.incomplete else OUTCOMES[self.outcome]


def window(period: ReconciliationPeriod) -> QuerySet[StockMovement]:
    """Movements of the item after the opening cutoff and up to the closing cutoff, per scope
    (a location added after the opening count starts from nothing)."""
    opening = dict(
        CountScope.objects.filter(count=period.opening_count).values_list(
            "scope_id", "cutoff_sequence"
        )
    )
    condition = Q(pk__in=[])
    for scope_id, cutoff in CountScope.objects.filter(count=period.closing_count).values_list(
        "scope_id", "cutoff_sequence"
    ):
        if scope_id in opening:
            condition |= Q(scope_id=scope_id, sequence__gt=opening[scope_id], sequence__lte=cutoff)
        else:
            # A location the opening count did not cover (added or reactivated since): only
            # what was posted after the opening count started; its earlier history makes the
            # period Incomplete instead (``uncovered_history``, gate G05-14).
            condition |= Q(
                scope_id=scope_id,
                posted_at__gt=period.opening_count.started_at,
                sequence__lte=cutoff,
            )
    return (
        StockMovement.objects.filter(condition)
        .select_related("reversal_of", "document", "batch", "location")
        .order_by("posted_at", "sequence")
    )


def uncovered_history(period: ReconciliationPeriod) -> bool:
    """A location in the closing count but not the opening one had stock movements before the
    opening count: stock may have been there uncounted."""
    opening = CountScope.objects.filter(count=period.opening_count).values("scope_id")
    scopes = CountScope.objects.filter(count=period.closing_count).exclude(scope_id__in=opening)
    return StockMovement.objects.filter(
        scope_id__in=scopes.values("scope_id"), posted_at__lte=period.opening_count.started_at
    ).exists()


def _observed_total(count: Count) -> tuple[Decimal, Decimal, int]:
    """(observed or book per line, book, uncounted lines)."""
    total = book = ZERO
    uncounted = 0
    for line in CountLine.objects.filter(count=count):
        book += line.book_quantity
        if line.observed_quantity is None:
            uncounted += 1
            total += line.book_quantity
        else:
            total += line.observed_quantity
    return total, book, uncounted


def _classify_movements(figures: Figures, rows: list[StockMovement]) -> None:
    issue_documents = {
        (row.reversal_of or row).document_id
        for row in rows
        if (row.reversal_of or row).kind == "issue"
    }
    drafts = {
        draft.posted_document_id: draft
        for draft in IssueDraft.objects.filter(posted_document_id__in=issue_documents)
    }
    linked = set(
        references.alive_links()
        .filter(issue__in=[draft.pk for draft in drafts.values()])
        .values_list("issue_id", flat=True)
    )
    for row in rows:
        base = row.reversal_of or row
        if base.kind in ("receipt", "opening"):
            figures.receipts += row.delta
        elif base.kind == "return":
            figures.returns -= row.delta
        elif base.kind == "adjustment":
            if base.reason not in COUNT_REASON_NAMES:
                figures.adjustments -= row.delta
        elif base.kind == "issue":
            draft = drafts.get(base.document_id)
            if draft is not None and draft.purpose in NON_SALE:
                figures.non_sale -= row.delta
            elif draft is not None and draft.pk in linked:
                figures.issues_referenced -= row.delta
            else:
                figures.issues_pending -= row.delta


def issue_movement(line: BillLine) -> StockMovement | None:
    """The stock movement of the issue that captured ``line`` (full capture), or None for a
    line entered from the bill book."""
    return (
        StockMovement.objects.filter(document_id=line.document_id, kind="issue")
        .order_by("sequence")
        .first()
    )


def before_count(movement: StockMovement, count: Count) -> bool:
    """The movement is inside the count's cutoff (an issue is wholly before or after a count:
    both lock the item's scopes)."""
    cutoff = (
        CountScope.objects.filter(count=count, scope_id=movement.scope_id)
        .values_list("cutoff_sequence", flat=True)
        .first()
    )
    if cutoff is None:  # a location the count did not cover: compare the times
        return movement.posted_at <= count.started_at
    return movement.sequence <= cutoff


def period_bill_lines(period: ReconciliationPeriod) -> tuple[list[BillLine], list[BillLine]]:
    """(lines in the period's Bq, count-day lines not yet assigned anywhere).

    A count-day line captured at an issue (full capture) needs no assignment and no ``BLA``:
    the issue's movement is before or after the count's cutoff, and that decides its period
    (gate G05-03). Only bill-book lines dated on a count day are assigned by a reviewer."""
    opening_day = count_day(period.opening_count)
    closing_day = count_day(period.closing_count)
    lines = references.alive_lines().filter(item_id=period.item_id, bill__bill_type="ordinary")
    # A count at the end of its day (S10's opening count) has its whole day before it: lines of
    # that day belong to the period that ends with it, not to a reviewer's choice (RR-1).
    closes_day = ends_its_day(period.closing_count)
    inside = lines.filter(bill__bill_date__gt=opening_day).filter(
        Q(bill__bill_date__lte=closing_day) if closes_day else Q(bill__bill_date__lt=closing_day)
    )
    boundary_days = [
        day
        for day, ends in (
            (opening_day, ends_its_day(period.opening_count)),
            (closing_day, closes_day),
        )
        if not ends
    ]
    mine = set(
        BoundaryAssignment.objects.filter(
            Q(count=period.closing_count, side="before")
            | Q(count=period.opening_count, side="after")
        ).values_list("bill_line_id", flat=True)
    )
    on_days = list(
        lines.filter(bill__bill_date__in=boundary_days)
        .select_related("bill", "document")
        .order_by("bill__bill_date", "id")
    )
    assigned = set(
        BoundaryAssignment.objects.filter(bill_line__in=[line.pk for line in on_days]).values_list(
            "bill_line_id", flat=True
        )
    )
    chosen = list(inside.select_related("bill", "document"))
    unassigned: list[BillLine] = []
    for line in on_days:
        if line.pk in assigned:
            if line.pk in mine:
                chosen.append(line)
            continue
        movement = issue_movement(line)
        if movement is None:
            unassigned.append(line)
            continue
        within = True
        if line.bill.bill_date == closing_day and not before_count(movement, period.closing_count):
            within = False
        if line.bill.bill_date == opening_day and before_count(movement, period.opening_count):
            within = False
        if within:
            chosen.append(line)
    return chosen, unassigned


def open_drafts(period: ReconciliationPeriod) -> list[str]:
    return counts.open_drafts(period.item_id, period.closing_count.observed_at)


def alive_reviews(period: ReconciliationPeriod) -> list[PeriodReview]:
    return list(
        PeriodReview.objects.filter(period=period, document__reversed_by__isnull=True)
        .select_related("document")
        .order_by("document__posted_at")
    )


def applied_alive(count: Count) -> PostedDocument | None:
    document = adjustments.applied_document(count)
    if document is None or PostedDocument.objects.filter(reversal_of=document).exists():
        return None
    return document


def compute(period: ReconciliationPeriod) -> Reconciliation:
    figures = Figures()
    figures.opening, _, opening_uncounted = _observed_total(period.opening_count)
    figures.closing, figures.closing_book, closing_uncounted = _observed_total(period.closing_count)
    rows = list(window(period))
    _classify_movements(figures, rows)
    chosen, unassigned = period_bill_lines(period)
    figures.billed = sum((line.quantity for line in chosen), ZERO)

    incomplete: list[str] = []
    if closing_uncounted:
        incomplete.append(f"{closing_uncounted} batch line(s) of the closing count uncounted")
    if opening_uncounted:
        incomplete.append(f"{opening_uncounted} batch line(s) of the opening count uncounted")
    if unassigned:
        incomplete.append(f"{len(unassigned)} bill line(s) dated on a count day to assign")
    incomplete.extend(open_drafts(period))
    if counts.is_stale(period.closing_count):
        incomplete.append("the closing count is stale: an earlier event was entered after it")
    if counts.is_stale(period.opening_count):
        # A movement entered after the opening count but dated before it is in this period's
        # window although the opening observation may already reflect it.
        incomplete.append("the opening count is stale: an earlier event was entered after it")
    if uncovered_history(period):
        incomplete.append("a location with earlier stock records was not in the opening count")

    if figures.usage < 0:
        outcome = "found_stock"
    elif period.mode == "full_capture" and figures.variance != 0:
        outcome = "stock_variance"
    elif figures.unmatched > 0:
        outcome = "unbilled_usage"
    elif figures.unmatched < 0:
        outcome = "bills_exceed"
    else:
        outcome = "agree"

    result = Reconciliation(
        period=period,
        figures=figures,
        outcome=outcome,
        incomplete=incomplete,
        bill_lines=chosen,
        boundary_open=unassigned,
        movements=rows,
        reviews=alive_reviews(period),
        applied=applied_alive(period.closing_count),
    )
    result.state = _state(result)
    return result


def _state(rec: Reconciliation) -> str:
    period = rec.period
    if CountSetAside.objects.filter(count=period.closing_count).exists():
        return "set_aside"
    confirmed_at = [review.document.posted_at for review in rec.reviews]
    if rec.applied is not None:
        confirmed_at.append(rec.applied.posted_at)
    if not confirmed_at:
        return "incomplete" if rec.incomplete else "review"
    first = min(confirmed_at)
    late = any(line.document.posted_at > first for line in rec.bill_lines)
    if rec.incomplete or late:
        return "stale"
    return "posted" if rec.applied is not None else "acknowledged"


def confirmed_windows() -> QuerySet[ReconciliationPeriod]:
    """Periods a reviewer acknowledged or posted usage for, and that are not set aside."""
    reviewed = PeriodReview.objects.filter(document__reversed_by__isnull=True).values("period_id")
    applied_counts = PostedDocument.objects.filter(
        source_kind=adjustments.COUNT_SOURCE, reversed_by__isnull=True
    ).values("source_id")
    return ReconciliationPeriod.objects.filter(
        Q(pk__in=reviewed) | Q(closing_count_id__in=applied_counts),
        closing_count__set_aside__isnull=True,
    ).select_related("opening_count", "closing_count")


def released_issue_ids() -> list[uuid.UUID]:
    """Issues posted pending in count-derived mode whose movement lies in a confirmed period
    leave S04's pending queue (G04-19, PROPOSED under Q-16): the period checked the medicine's
    bill lines against the counts instead, and S04 refuses to link a count-derived issue to a
    bill unless its movement lies before every period, where nothing here would release it
    (``issuing.references.bill_expected_for``, D04-32). The issue's own ``posted_mode``
    decides, not the period's mode, so an issue posted under a count-derived clinic default in
    a full-capture item's period (or before a mode change) is released too (gate G05-04).
    Reversing the confirmation, or the period becoming stale, puts them back.

    Bounded (gate G05-14): only periods of items that have such pending issues, and a period
    is computed only when one of those issues lies in its window."""
    candidates = (
        IssueDraft.objects.filter(
            status="posted",
            posted_mode="count_derived",
            posted_document__reversed_by__isnull=True,
        )
        .exclude(pending_reason="")
        .exclude(pk__in=references.alive_links().values("issue_id"))
    )
    by_document = dict(candidates.values_list("posted_document_id", "pk"))
    if not by_document:
        return []
    items = set(candidates.values_list("item_id", flat=True))
    released: list[uuid.UUID] = []
    for period in confirmed_windows().filter(item_id__in=items):
        documents = set(
            window(period)
            .filter(kind="issue", reversal_of__isnull=True, document_id__in=list(by_document))
            .values_list("document_id", flat=True)
        )
        if not documents or compute(period).state not in ("acknowledged", "posted"):
            continue
        released.extend(by_document[document] for document in documents)
    return released


# --- commands ---------------------------------------------------------------------------------


def lock_period(period_id: uuid.UUID) -> ReconciliationPeriod:
    period = (
        ReconciliationPeriod.objects.select_for_update()
        .select_related("opening_count", "closing_count")
        .filter(pk=period_id)
        .first()
    )
    if period is None:
        raise ClinicError(ErrorCode.FORBIDDEN, adjustments.NOT_VISIBLE)
    return period


def hold_bills(lines: Iterable[BillLine]) -> list[PostedDocument]:
    """FOR SHARE on each bill line's documents (S04's ``hold_documents``), so a bill reversal
    either waits and then sees this command's dependency, or wins and the bill is gone."""
    documents: dict[uuid.UUID, PostedDocument] = {}
    for line in lines:
        documents[line.bill.document_id] = line.bill.document
        documents[line.document_id] = line.document
    references.hold_documents(list(documents))
    return list(documents.values())


def _require_complete(rec: Reconciliation) -> None:
    if rec.state == "set_aside":
        raise _invalid("This period's closing count was set aside.")
    if rec.incomplete:
        raise ClinicError(
            ErrorCode.RECONCILIATION_INCOMPLETE,
            "This period is incomplete: " + "; ".join(rec.incomplete) + ".",
            suggested_next_action="Resolve the listed items first; nothing was changed.",
        )


def assign_boundary(
    ctx: CommandContext,
    *,
    key: object,
    bill_line_id: uuid.UUID | str,
    count_id: uuid.UUID | str,
    side: str,
) -> Outcome:
    """Assign one bill line dated on a count day to the period ending with that count
    (``before``) or the one starting with it (``after``). Once per line."""
    line_uuid = uuid.UUID(str(bill_line_id))
    count_uuid = uuid.UUID(str(count_id))
    if side not in ("before", "after"):
        raise _invalid("Choose the period ending or the period starting that day.", side="Choose.")

    def body(posting: Posting) -> dict[str, Any]:
        line = (
            references.alive_lines().select_related("bill", "document").filter(pk=line_uuid).first()
        )
        # The count row FOR UPDATE: setting it aside takes the same lock, so a line is never
        # assigned to a count that is being set aside.
        count = Count.objects.select_for_update().filter(pk=count_uuid, status="posted").first()
        if line is None or count is None or line.item_id != count.item_id:
            raise _invalid("That bill line or count is not available.")
        if CountSetAside.objects.filter(count=count).exists():
            raise _invalid("That count was set aside; a line is assigned to a count that stays.")
        if line.bill.bill_type != "ordinary":
            raise _invalid("A missing-medicine bill line belongs to its case, not to a period.")
        if line.bill.bill_date != count_day(count):
            raise _invalid("Only a bill line dated on the count day is a boundary line.")
        if ends_its_day(count):
            raise _invalid(
                "This count is the shelf at the end of its day: a bill line of that day is "
                "before it, so it is not assigned."
            )
        if issue_movement(line) is not None:
            raise _invalid(
                "This bill line was written at an issue; its period follows the issue's time, "
                "so it is not assigned."
            )
        if BoundaryAssignment.objects.filter(bill_line=line).exists():
            raise ClinicError(
                ErrorCode.BILL_LINE_ASSIGNED,
                "This bill line is already assigned to a period.",
            )
        bills = hold_bills([line])
        # Read again after the hold: a reversal that won the race leaves the line void.
        if not references.alive_lines().filter(pk=line.pk).exists():
            raise _invalid("That bill was reversed; nothing was changed.")
        document = posting.open_document(
            ASSIGNMENT,
            source_kind=ASSIGNMENT_SOURCE,
            source_id=line.pk,
            reason=f"Bill line assigned to the period {side} the count of {count_day(count)}",
        )
        for bill in bills:
            posting.depends_on(document, bill, "boundary_assignment")
        posting.checkpoint("boundary.after_document")
        BoundaryAssignment.objects.create(bill_line=line, count=count, side=side, document=document)
        return {"bill_line": str(line.pk), "count": str(count.pk), "side": side}

    return run_command(
        ctx,
        operation=ASSIGN_OPERATION,
        key=key,
        payload={"bill_line": line_uuid, "count": count_uuid, "side": side},
        capabilities=(REVIEW_CAPABILITY,),
        classification="stock",
        body=body,
    )


def acknowledge(
    ctx: CommandContext, *, key: object, period_id: uuid.UUID | str, note: str = ""
) -> Outcome:
    """The reviewer acknowledges a complete period as shown (``RCN``). The document depends on
    the period's bill lines and assignments, so none of them is reversed silently afterwards."""
    period_uuid = uuid.UUID(str(period_id))
    cleaned = " ".join((note or "").split())
    if len(cleaned) > NOTE_LIMIT:
        raise _invalid(f"The note is longer than {NOTE_LIMIT} characters.", note="Too long.")

    def body(posting: Posting) -> dict[str, Any]:
        period = lock_period(period_uuid)
        if ctx.actor.pk in adjustments.makers(period.closing_count):
            # Gate G05-19: as for applying a count, whoever entered or saved the closing
            # count's observations does not acknowledge its period (provisional under Q-03).
            raise adjustments.separation_required(
                "Maker and reviewer stay separate: you entered or saved this period's closing "
                "count, so a second person acknowledges it."
            )
        rec = compute(period)
        _require_complete(rec)
        if rec.reviews:
            raise _invalid("This period is already acknowledged.")
        bills = hold_bills(rec.bill_lines)
        again = compute(period)
        if again.figures.as_dict() != rec.figures.as_dict() or again.incomplete:
            raise ClinicError(
                ErrorCode.VERSION_CONFLICT,
                "The period changed while it was acknowledged; review it again.",
            )
        document = posting.open_document(
            REVIEW,
            source_kind=REVIEW_SOURCE,
            source_id=uuid.uuid4(),
            reason=(cleaned or f"Period acknowledged: {OUTCOMES[rec.outcome]}")[:300],
        )
        for bill in bills:
            posting.depends_on(document, bill, "period_review")
        for assignment in BoundaryAssignment.objects.filter(
            bill_line__in=[line.pk for line in rec.bill_lines]
        ).select_related("document"):
            posting.depends_on(document, assignment.document, "period_review")
        posting.checkpoint("period.after_document")
        PeriodReview.objects.create(period=period, document=document, note=cleaned)
        result: dict[str, Any] = {"period": str(period.pk), "outcome": rec.outcome}
        result.update(followups.after_period_reviewed(posting, rec, document))
        return result

    return run_command(
        ctx,
        operation=ACKNOWLEDGE_OPERATION,
        key=key,
        payload={"period": period_uuid, "note": cleaned},
        capabilities=(REVIEW_CAPABILITY,),
        classification="stock",
        body=body,
    )


def usage_split(rec: Reconciliation) -> tuple[Decimal, dict[int, Decimal]]:
    """Count-derived usage to post now and its allocation over the closing count's decreases.

    Bill-supported usage is min(U - N, Bq); sale issues already posted in the period are part
    of it and are not posted again. The rest of the closing count's decrease stays a count
    correction with the cause unresolved; an increase is found stock (never usage)."""
    figures = rec.figures
    supported = max(min(figures.usage - figures.non_sale, figures.billed), ZERO)
    wanted = max(supported - figures.sale_issues, ZERO)
    split: dict[int, Decimal] = {}
    left = wanted
    for line in CountLine.objects.filter(count=rec.period.closing_count).order_by("line_no"):
        delta = counts.line_delta(line)
        if delta is None or delta >= 0 or left <= 0:
            continue
        part = min(-delta, left)
        split[line.line_no] = part
        left -= part
    return wanted - left, split


def post_usage(
    ctx: CommandContext, *, key: object, period_id: uuid.UUID | str, note: str = ""
) -> Outcome:
    """Count-derived mode: apply the closing count's difference as bill-linked usage plus a
    count correction for the rest (cause unresolved). One ``ADJ`` per count, ever."""
    period_uuid = uuid.UUID(str(period_id))
    cleaned = " ".join((note or "").split())[:NOTE_LIMIT]

    def body(posting: Posting) -> dict[str, Any]:
        period = lock_period(period_uuid)
        if period.mode != "count_derived":
            raise _invalid(
                "This period is in full-capture mode: apply the closing count's differences "
                "from the count review."
            )
        closing = adjustments.lock_applicable(ctx, period.closing_count_id)
        if superseded(closing):
            raise _invalid("A later count of this medicine supersedes this period's count.")
        rec = compute(period)
        _require_complete(rec)
        usage, split = usage_split(rec)
        bills = hold_bills(rec.bill_lines)
        # The bills are held now: read the period again, so a bill reversed between the first
        # read and the hold cannot leave usage computed from it.
        if compute(period).figures.as_dict() != rec.figures.as_dict():
            raise ClinicError(
                ErrorCode.VERSION_CONFLICT,
                "The period changed while this was prepared; open it again.",
            )
        lines = adjustments.count_lines(posting, closing, split=split)
        if not lines:
            raise _invalid("The closing count found no difference; there is nothing to post.")
        document = posting.open_document(
            adjustments.ADJUSTMENT,
            source_kind=adjustments.COUNT_SOURCE,
            source_id=closing.pk,
            created_by=adjustments.maker_of(closing),
            reason=(cleaned or "Count-derived usage; remainder cause unresolved")[:300],
        )
        for bill in bills:
            posting.depends_on(document, bill, "count_derived_usage")
        adjustments.lock_fresh(closing)
        movements = ledger.post_lines(posting, document, lines)
        posting.checkpoint("adjustment.after_lines")
        total = sum((Decimal(str(line.delta)) for line in lines), ZERO)
        result: dict[str, Any] = {
            "period": str(period.pk),
            "usage": plain(usage),
            "unresolved": plain(total + usage),
            "movements": len(movements),
            "financial_effect": "none",
        }
        result.update(followups.after_count_applied(posting, closing, document))
        return result

    return run_command(
        ctx,
        operation=USAGE_OPERATION,
        key=key,
        payload={"period": period_uuid, "note": cleaned},
        capabilities=(adjustments.ADJUST, REVIEW_CAPABILITY),
        classification="stock",
        body=body,
    )


def set_aside_refusal(count: Count) -> str:
    """Why a saved count cannot be set aside ("" when it can). ``set_aside`` asks again under
    the scope locks; the review page asks without them, to offer the action or say why not."""
    latest = latest_count(count.item_id)
    if latest is None or latest.pk != count.pk:
        return (
            "Only the medicine's latest count is set aside: set the later count aside first, "
            "if nothing was posted, assigned or acknowledged from it."
        )
    if adjustments.applied_document(count) is not None:
        return "Differences were posted from this count; it stays."
    if BoundaryAssignment.objects.filter(count=count).exists():
        return "Bill lines were assigned at this count's day; it stays."
    period = period_of(count)
    if period is not None and alive_reviews(period):
        return "This count's period is acknowledged; reopen the review first."
    return ""


def set_aside(authority: Authority, count_id: uuid.UUID | str, *, reason: str) -> CountSetAside:
    """Set aside the item's latest count (a stale or mistaken observation) while nothing was
    posted or acknowledged from it; the next count then closes the period before it."""
    authority.require(REVIEW_CAPABILITY)
    user = adjustments.actor(authority)
    cleaned = " ".join((reason or "").split())
    if not cleaned:
        raise _invalid("Give the reason.", reason="Required.")
    if len(cleaned) > NOTE_LIMIT:
        raise _invalid(f"The reason is longer than {NOTE_LIMIT} characters.", reason="Too long.")
    return _set_aside(count_id, user=user, at=authority.at, reason=cleaned)


def set_aside_reversed_opening(
    count_id: uuid.UUID | str, *, actor: User, at: datetime, reason: str
) -> CountSetAside:
    """Set aside S10's opening count when its stock opening is reversed, inside the reversal
    (root gate round 3, GE-03): the reversed opening no longer says what stood, so its count
    must not open a period, or the next count's period reads the reversal as a negative
    receipt and reports found stock. The next count is then the medicine's first, and its
    differences are applied from a book of zero. Asked under the reversal's capability, so no
    review capability is required; the same refusals as :func:`set_aside` apply."""
    return _set_aside(count_id, user=actor, at=at, reason=reason[:NOTE_LIMIT])


def _set_aside(
    count_id: uuid.UUID | str, *, user: User, at: datetime, reason: str
) -> CountSetAside:
    cleaned = reason
    with transaction.atomic():
        count = Count.objects.select_for_update().filter(pk=count_id, status="posted").first()
        if count is None:
            raise _invalid("Only a saved count is set aside.")
        # Stock tier (gate G05-11): the item's scopes in the ledger's order, as a count start
        # and a count save take them, so a count in progress refuses (COUNT_IN_PROGRESS) and a
        # later count cannot be saved with this one as its opening while it is set aside.
        ledger.lock_scopes(
            (count.item_id, location)
            for location in CountScope.objects.filter(count=count).values_list(
                "location_id", flat=True
            )
        )
        refusal = set_aside_refusal(count)
        if refusal:
            raise _invalid(refusal)
        row = CountSetAside.objects.create(count=count, reason=cleaned, set_by=user, set_at=at)
        AuditEvent.objects.create(
            at=at,
            action="reconciliation.count.set_aside",
            outcome="ok",
            classification="stock",
            actor=user,
            change={"count": str(count.pk), "item": str(count.item_id), "reason": cleaned},
        )
        faults.checkpoint("count.after_set_aside")
        return row
