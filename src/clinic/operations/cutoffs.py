"""Opening cutoffs: an additive registry the posting services ask (wave board G10-20).

An opening (S10's cash, pay and stock openings) says what stood at its cutoff, so anything dated
on or before that cutoff for the same thing is already in it: posting it afterwards would count
it twice. The module that owns the openings registers a reader per subject; each posting
service asks :func:`refuse_on_or_before` (cash, pay) or :func:`refuse_stock_before_opening`
(stock) after taking the lock its subject's opening is posted under, and refuses. With no
reader registered, or no standing opening of the subject, nothing changes.

Subjects and what their cutoff means (decision D10-40):

- ``cash_account`` (a ``CashAccount`` id): the opening is the account's balance at the **end**
  of its cutoff date. A posting whose posting date or event date (received, paid, transferred)
  is on or before that date is refused; so is a cash close whose cutoff is on or before it.
  Lock: the cash account's ``Account`` row (``finance.cash.lock_accounts``), which S10 takes
  before it checks that the opening is the account's first record.
- ``employee`` (an ``Employee`` id): unpaid pay at the end of the cutoff date. An accrual or
  correction for a period starting on or before it, and a payment whose posting or paid date is
  on or before it, are refused. Lock: the payroll payable account, which S10's pay opening, an
  accrual's approval, a correction and a pay payment all take (``lock_accounts``).
- ``item`` (an ``Item`` id): the medicine's shelf at the **end** of its cutoff date, as for
  cash and pay (root gate round 1, GC-01). S10 posts a stock opening only after its cutoff day
  has ended and records its opening count as observed at the last instant of that day
  (:func:`end_of_day`). A stock posting whose event (the document's ``occurred_at``) is at or
  before that observation, whose draft was made at or before it, or whose posting or source
  date (delivery, dispatch) is on or before the cutoff date is refused: the opening already
  counts it, and S05 would otherwise make the opening count stale. What happened after the
  cutoff day but before the import posted is entered afterwards with its own time. Lock: the
  item's stock scopes (``inventory.ledger.lock_scopes``), which S10 takes for every counted
  location before it checks that the opening is the item's first record.

A reversal of the opening lifts its guard (only standing openings are read). Readers are
registered by the owning app's ``ready()`` and must return ``None`` for subjects they do not
open. A second hook, :data:`DRAFT_GUARDS`, lets a module refuse posting an opening draft it
created for its own posting path (S10's supplier opening rows, G10-16).
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Final

from django.utils import timezone

from clinic.shared.errors import ClinicError, ErrorCode

SUBJECTS: Final = ("cash_account", "employee", "item")


@dataclass(frozen=True, slots=True)
class OpeningCutoff:
    """A standing opening of one subject: its document and cutoff (and, for stock, the
    opening count's observation)."""

    subject: str
    document_id: uuid.UUID
    number: str
    cutoff_date: date
    observed_at: datetime | None = None
    count_id: uuid.UUID | None = None


CutoffReader = Callable[[uuid.UUID], OpeningCutoff | None]
CUTOFF_READERS: dict[str, list[CutoffReader]] = {}

# item id -> the cutoff date of a submitted or approved opening of the item that waits to
# post, or None (round 2, RR-2; round 3, GD-01, GD-04, RS-3).
PendingReader = Callable[[uuid.UUID], date | None]
PENDING_READERS: list[PendingReader] = []

# (draft kind, draft id) -> raise ClinicError to refuse posting it outside its owner's path.
DraftGuard = Callable[[str, uuid.UUID], None]
DRAFT_GUARDS: list[DraftGuard] = []


def end_of_day(day: date) -> datetime:
    """The last instant of ``day`` in the clinic's zone: a stock opening's observation."""
    start = timezone.make_aware(datetime.combine(day + timedelta(days=1), time.min))
    return start - timedelta(microseconds=1)


def register_cutoff_reader(subject: str, reader: CutoffReader) -> CutoffReader:
    if subject not in SUBJECTS:
        raise RuntimeError(f"Unknown opening subject {subject!r}.")
    readers = CUTOFF_READERS.setdefault(subject, [])
    if reader not in readers:
        readers.append(reader)
    return reader


def register_pending_reader(reader: PendingReader) -> PendingReader:
    if reader not in PENDING_READERS:
        PENDING_READERS.append(reader)
    return reader


def register_draft_guard(guard: DraftGuard) -> DraftGuard:
    if guard not in DRAFT_GUARDS:
        DRAFT_GUARDS.append(guard)
    return guard


def opening_cutoff(subject: str, subject_id: uuid.UUID | str | None) -> OpeningCutoff | None:
    """The standing opening of ``subject_id`` with the latest cutoff, or None. Call under the
    subject's lock (module docstring) so an opening being posted is waited for and then seen."""
    if subject_id is None:
        return None
    ident = uuid.UUID(str(subject_id))
    found: OpeningCutoff | None = None
    for reader in CUTOFF_READERS.get(subject, []):
        opening = reader(ident)
        if opening is not None and (found is None or opening.cutoff_date > found.cutoff_date):
            found = opening
    return found


_WHAT: Final = {
    "cash_account": "This cash account's opening balance",
    "employee": "This staff record's opening unpaid pay",
    "item": "This medicine's opening stock",
}


def _refusal(opening: OpeningCutoff, field: str, detail: str) -> ClinicError:
    return ClinicError(
        ErrorCode.INVALID_VALUE,
        f"{_WHAT[opening.subject]} {opening.number} already contains everything up to its "
        f"cutoff {opening.cutoff_date:%Y-%m-%d}; nothing was posted.",
        field_errors={field: [detail]},
        # Leave-it-out first: a date moved past the cutoff is not caught (round 3, GD-06).
        suggested_next_action=(
            "If it happened on or before the cutoff, leave it out: the opening already counts "
            "it. Only if it happened after the cutoff, enter its true date."
        ),
    )


def refuse_while_pending(item_id: uuid.UUID | str, *, field: str, reversal: bool = False) -> None:
    """Refuse a stock posting or S05 count of a medicine that a submitted or approved stock
    import, not yet posted, opens: the opening must be the medicine's first record, so the
    import would refuse the medicine for good (round 2, RR-2; round 3, GD-01, GD-03, GD-04).
    Released when the import posts, is withdrawn (by its preparer, before approval) or is
    abandoned (by its preparer, or by a second person who holds the permissions its approval
    and posting need, RS-1). A medicine with a standing opening is not held (RS-6); the advice
    depends on whether the thing happened on or before the import's cutoff day (RS-3)."""
    ident = uuid.UUID(str(item_id))
    if opening_cutoff("item", ident) is not None:
        return
    cutoff = next((day for reader in PENDING_READERS if (day := reader(ident))), None)
    if cutoff is None:
        return
    # Withdrawing does not change a row's quantity, so a correction goes through abandoning.
    abandoned = (
        "the import is abandoned (by its preparer, or by a person who may approve and post it, "
        "in Settings, Import)"
    )
    if reversal:
        advice = (
            "This document already moved the medicine, so the import cannot open it as it "
            f"stands: {abandoned}, then this is reversed."
        )
    else:
        advice = (
            f"If it happened on or before {cutoff:%Y-%m-%d}, it belongs on the import's count "
            f"sheet, not here: {abandoned} and the corrected sheet imported. If it happened "
            "after that day, enter it with the time it happened once the import has posted (a "
            "second person approves and posts it)."
        )
    raise ClinicError(
        ErrorCode.INVALID_VALUE,
        "This medicine is in a stock import that is submitted or approved and not yet "
        "posted; its opening must be its first record, so nothing was posted.",
        field_errors={field: ["The opening stock is not posted yet."]},
        suggested_next_action=advice,
    )


def refuse_on_or_before(
    subject: str,
    subject_id: uuid.UUID | str | None,
    dates: Iterable[date | None],
    *,
    field: str,
) -> None:
    """Refuse when any of ``dates`` is on or before the cutoff of the subject's standing opening
    (cash and pay: the opening is the position at the end of its cutoff date)."""
    given = [d for d in dates if d is not None]
    if not given:
        return
    opening = opening_cutoff(subject, subject_id)
    if opening is not None and min(given) <= opening.cutoff_date:
        raise _refusal(opening, field, "On or before the opening's cutoff.")


def refuse_stock_before_opening(
    item_id: uuid.UUID | str,
    *,
    event_at: datetime,
    dates: Iterable[date | None] = (),
    drafted_at: datetime | None = None,
    field: str = "occurred_at",
    reversal: bool = False,
) -> None:
    """Refuse a stock posting of the item that its standing opening already counts: an event
    at or before the opening count's observation (the end of the cutoff day), a draft made at
    or before it (S05's two staleness rules), or a posting or source date on or before the
    cutoff date. Call under the item's scope locks. ``event_at`` is the document's event time:
    for an issue the time the person states (by default the posting), for a delivery check
    its save and for an adjustment its entry, which the person cannot choose; a return's is
    its posting (D04-31, D03-24, D05-32)."""
    opening = opening_cutoff("item", item_id)
    if opening is None:
        refuse_while_pending(item_id, field=field, reversal=reversal)
        return
    observed = opening.observed_at
    given = [d for d in dates if d is not None]
    # The draft rule answers first: a delivery check's and an adjustment's event is its time
    # of entry, so their refusal must not suggest choosing another time (GC-02).
    if observed is not None and drafted_at is not None and drafted_at <= observed:
        raise ClinicError(
            ErrorCode.INVALID_VALUE,
            f"{_WHAT[opening.subject]} {opening.number} already contains everything up to its "
            f"cutoff {opening.cutoff_date:%Y-%m-%d}; nothing was posted.",
            field_errors={field: ["Entered on or before the opening's cutoff day."]},
            suggested_next_action=(
                f"If it happened on or before {opening.cutoff_date:%Y-%m-%d}, leave it out: "
                "the opening already counts it, so abandon this draft. Only if it happened "
                "after that day, abandon it and enter it again."
            ),
        )
    if observed is not None and event_at <= observed:
        raise _refusal(opening, field, "Happened on or before the opening's cutoff day.")
    if given and min(given) <= opening.cutoff_date:
        raise _refusal(opening, field, "Dated on or before the opening's cutoff.")


def refuse_count_before_opening(
    item_id: uuid.UUID | str, count_id: uuid.UUID, observed_at: datetime | None
) -> None:
    """Refuse applying a count of the item observed at or before its standing opening count
    (other than that count itself): its differences are already in the opening. Call under the
    item's scope locks (review round 1, R1-1; root gate GC-05)."""
    opening = opening_cutoff("item", item_id)
    if opening is None or opening.observed_at is None or opening.count_id == count_id:
        return
    if observed_at is not None and observed_at <= opening.observed_at:
        raise _refusal(opening, "count", "Observed on or before the opening's cutoff day.")


def require_own_path(kind: str, draft_id: uuid.UUID | str) -> None:
    """Let the module that created an opening draft refuse posting it outside its own path."""
    ident = uuid.UUID(str(draft_id))
    for guard in DRAFT_GUARDS:
        guard(kind, ident)


__all__ = [
    "CUTOFF_READERS",
    "DRAFT_GUARDS",
    "PENDING_READERS",
    "OpeningCutoff",
    "end_of_day",
    "opening_cutoff",
    "refuse_count_before_opening",
    "refuse_on_or_before",
    "refuse_stock_before_opening",
    "refuse_while_pending",
    "register_cutoff_reader",
    "register_draft_guard",
    "register_pending_reader",
    "require_own_path",
]
