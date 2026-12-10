"""The cutoff read service of S10's openings (wave board G10-20; decisions D10-38, D10-40).

Registered by ``ImportsConfig.ready()`` with :mod:`clinic.operations.cutoffs`, which the posting
services of S03, S04, S05, S06, S07 and S08 ask. Each reader returns the standing opening of
one subject (an opening whose document has not been reversed), or None:

- a cash account: its ``CashOpening`` (one per account);
- an employee: the latest-cutoff standing ``PayOpening`` (aggregate or detailed rows of one
  staff record share a cutoff in practice; the latest one decides);
- an item: its ``StockOpening`` with the opening count's observation.

The draft guard refuses posting an S06 supplier opening draft that an import row created,
except inside that import's own posting (``openings.post``, after the control-sheet approval;
G10-16). The marker is a context variable set only by the import's supplier poster, so no
route can pass it as a parameter.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date

from clinic.finance.models import CashAccount, JournalLine
from clinic.imports.models import (
    CashOpening,
    PayOpening,
    StagedBatch,
    StagedRow,
    StockOpening,
)
from clinic.inventory.models import StockMovement
from clinic.operations import cutoffs
from clinic.operations.cutoffs import OpeningCutoff
from clinic.operations.kernel import CommandContext
from clinic.operations.models import PostedDocument
from clinic.shared.errors import ClinicError, ErrorCode

SUPPLIER_OPENING_DRAFT = "supplier_opening"

# The staged batch whose posting is running in this thread, set by ``openings._post_supplier``.
_POSTING_BATCH: ContextVar[uuid.UUID | None] = ContextVar("clinic_import_posting", default=None)


def cash_account_cutoff(cash_account_id: uuid.UUID) -> OpeningCutoff | None:
    found = (
        CashOpening.objects.filter(
            cash_account_id=cash_account_id, document__reversed_by__isnull=True
        )
        .select_related("document")
        .first()
    )
    if found is None:
        return None
    return OpeningCutoff(
        "cash_account", found.document_id, found.document.number, found.cutoff_date
    )


def employee_cutoff(employee_id: uuid.UUID) -> OpeningCutoff | None:
    found = (
        PayOpening.objects.filter(employee_id=employee_id, document__reversed_by__isnull=True)
        .select_related("document")
        .order_by("-cutoff_date", "document__number")
        .first()
    )
    if found is None:
        return None
    return OpeningCutoff("employee", found.document_id, found.document.number, found.cutoff_date)


def item_cutoff(item_id: uuid.UUID) -> OpeningCutoff | None:
    found = (
        StockOpening.objects.filter(item_id=item_id, document__reversed_by__isnull=True)
        .select_related("document", "count")
        .first()
    )
    if found is None:
        return None
    return OpeningCutoff(
        "item",
        found.document_id,
        found.document.number,
        found.cutoff_date,
        observed_at=found.count.observed_at,
        count_id=found.count_id,
    )


def item_pending(item_id: uuid.UUID) -> date | None:
    """The cutoff date of a stock batch still waiting to post (a draft, submitted or approved)
    with a valid row of the medicine, or None (RR-2; GD-01: posting and abandoning change the
    draft's ``status``, not its ``stage``, so both release it, and withdrawing takes the stage
    back to validated; GD-04: held from submission). Nothing is held inside an import's
    posting: its own opening count is not refused, and a second waiting batch of the same
    medicine does not refuse it either (RS-2), since the posting checks the first record
    itself under the scope locks; the other batch is then refused at its posting, and holds
    nothing once the opening stands (RS-6). Read without a lock: a posting racing the
    submission can still post first, and the import then refuses the medicine as before."""
    waiting = StagedBatch.objects.filter(
        target="stock", status="draft", stage__in=("submitted", "approved")
    )
    if _POSTING_BATCH.get() is not None:
        return None
    return (
        StagedBatch.objects.filter(
            pk__in=StagedRow.objects.filter(
                batch_id__in=waiting.values("pk"), state="valid", mapped__item=str(item_id)
            ).values("batch_id")
        )
        .order_by("cutoff_date")
        .values_list("cutoff_date", flat=True)
        .first()
    )


def no_reversal_into_an_opening(ctx: CommandContext, original: PostedDocument) -> None:
    """A reversal is dated today and undoes its original's event: refuse it, like any posting,
    when that falls on or before the cutoff of a standing opening of an account, staff record
    or medicine the original moved (the opening's own reversal is not refused: it lifts the
    guard). Registered with ``REVERSAL_CHECKS``; the database repeats the cash and stock rules
    when the reversal's lines are inserted (migrations 0005 and 0007)."""
    if any(
        model.objects.filter(document=original).exists()
        for model in (CashOpening, PayOpening, StockOpening)
    ):
        return
    today = ctx.business_date
    lines = JournalLine.objects.filter(journal__document=original)
    cash_ids = CashAccount.objects.filter(account_id__in=lines.values("account_id"))
    for cash_id in sorted(cash_ids.values_list("pk", flat=True), key=str):
        cutoffs.refuse_on_or_before("cash_account", cash_id, [today], field="posting_date")
    employees = lines.filter(counterparty_kind="employee").values_list("counterparty_id", flat=True)
    for employee_id in sorted(set(employees), key=str):
        cutoffs.refuse_on_or_before("employee", employee_id, [today], field="posting_date")
    items = StockMovement.objects.filter(document=original).values_list("item_id", flat=True)
    for item_id in sorted(set(items), key=str):
        cutoffs.refuse_stock_before_opening(
            item_id, event_at=original.occurred_at, dates=[today], field="posting_date",
            reversal=True,
        )  # fmt: skip


@contextmanager
def posting_batch(batch_id: uuid.UUID) -> Iterator[None]:
    """Mark the import posting of ``batch_id`` as running for the S06 drafts it posts."""
    token = _POSTING_BATCH.set(batch_id)
    try:
        yield
    finally:
        _POSTING_BATCH.reset(token)


def supplier_draft_guard(kind: str, draft_id: uuid.UUID) -> None:
    """An S06 opening draft created by an import row is posted only by that import's posting."""
    if kind != SUPPLIER_OPENING_DRAFT:
        return
    batch_id = (
        StagedRow.objects.filter(supplier_opening_id=draft_id)
        .values_list("batch_id", flat=True)
        .first()
    )
    if batch_id is None:
        return
    if _POSTING_BATCH.get() != batch_id:
        raise ClinicError(
            ErrorCode.FORBIDDEN,
            "This opening balance belongs to a trial import; it is posted with its batch, after "
            "the control sheet is approved, and is abandoned only by withdrawing or abandoning "
            "that batch.",
            suggested_next_action="Open the import batch in Settings, Import.",
        )


__all__ = [
    "cash_account_cutoff",
    "employee_cutoff",
    "item_cutoff",
    "item_pending",
    "posting_batch",
    "supplier_draft_guard",
]
