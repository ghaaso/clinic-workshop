"""The bill reference registry (S04; notebook amendment, Q-16 PROPOSED).

A bill reference records a bill as written: handwritten bill book (book, number, page) or
another bill source, a date, a type (ordinary or missing-medicine) and item lines in exact base
units. There is no field for patient details. It has no stock or money effect and proves no
handover or cash: it is a reference for reconciliation (S05) and for a pending issue.

Two ways in, both people's explicit entries (a bill is never derived from stock, a count, a
discrepancy or a reversal):

- **Bill-book entry** (UI-18 to UI-20, ``reference.record``): a draft in three steps posted as
  one ``bill_entry`` document (``BIL``). In count-derived mode its lines are period bill lines,
  independent of issues, for S05's reconciliation. In full-capture mode an entry may be made
  for one pending issue and then links the matching line to it.
- **Captured at issue time** (full-capture mode): the issue command records the bill's book and
  number under the issue's own document and links its line to the issue; a second issue on the
  same bill adds its line to that captured bill or links to a recorded line with quantity left.

The same book and number is recorded once among bills that are not void; void is derived from
a reversal of the recording document, so the check runs under a transaction-scoped advisory
lock on the bill's identity rather than a unique index. A missing-medicine bill is never linked
to an issue (it belongs to a discrepancy case, S05). Links never exceed the line's quantity.
"""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal
from typing import Any, Final

from django.db import connection, transaction
from django.db.models import (
    DecimalField,
    ExpressionWrapper,
    F,
    Max,
    OuterRef,
    QuerySet,
    Subquery,
    Sum,
    Value,
)
from django.db.models.functions import Coalesce
from django.utils import timezone

from clinic.catalogue.models import Item, UnitConversion
from clinic.catalogue.services import (
    current_conversions,
    freeze_conversion,
    freeze_item_units,
)
from clinic.identity.models import User
from clinic.identity.permissions import Authority
from clinic.inventory.models import StockMovement
from clinic.issuing.models import (
    BILL_SOURCE_NAMES,
    BILL_TYPE_NAMES,
    BillEntryDraft,
    BillEntryDraftLine,
    BillLine,
    BillReference,
    IssueBillLink,
    IssueDraft,
)
from clinic.operations import drafts
from clinic.operations.kernel import (
    CommandContext,
    DocumentType,
    Outcome,
    Posting,
    register_document_type,
    run_command,
)
from clinic.operations.models import PostedDocument
from clinic.shared.errors import ClinicError, ErrorCode
from clinic.shared.text import bounded_key

RECORD: Final = "reference.record"
OPERATION: Final = "reference.record_bill"
SOURCE_KIND: Final = "issuing.bill_entry"
BILL_ENTRY = register_document_type(
    DocumentType("bill_entry", "BIL", "stock", "stock.reverse", label="Bill-book entry")
)
# Namespace of the advisory lock on one bill identity (source, book, number).
_BILL_LOCK_NAMESPACE: Final = 2041
NOT_VISIBLE: Final = "You cannot perform or view this."
LINKS_BILL_LINE: Final = "links_bill_line"
ADDS_TO_BILL: Final = "adds_to_bill"
LINKS_ISSUE: Final = "links_issue"


def _invalid(message: str, **field_errors: str) -> ClinicError:
    return ClinicError(
        ErrorCode.INVALID_VALUE,
        message,
        field_errors={key: [value] for key, value in field_errors.items()} or None,
    )


def fitted(text: str, limit: int, field: str, what: str) -> str:
    """Spacing normalized; longer than ``limit`` is refused, never cut, since a cut book or
    number could match another bill (review round 1)."""
    cleaned = " ".join((text or "").split())
    if len(cleaned) > limit:
        raise _invalid(
            f"The {what} is longer than {limit} characters; check it and enter it as written.",
            **{field: f"At most {limit} characters."},
        )
    return cleaned


def reference_key(text: str, limit: int = 32) -> str:
    """Comparison key of a book or bill number: no case, spacing or punctuation (as S03 compares
    supplier references, D03-21)."""
    return "".join(ch for ch in bounded_key(text, limit, "reference") if ch.isalnum())


def actor(authority: Authority) -> User:
    if authority.user is None or not authority.authenticated:
        raise ClinicError(ErrorCode.AUTH_EXPIRED, "Sign in again to continue.")
    return authority.user


def require_reference_text(book: str, number: str) -> None:
    if not reference_key(book):
        raise _invalid("Enter the bill book as written on it.", bill_book="Letters or digits.")
    if not reference_key(number):
        raise _invalid("Enter the bill number as written.", bill_number="Letters or digits.")


# --- what is alive ----------------------------------------------------------------------------


def alive_bills() -> QuerySet[BillReference]:
    return BillReference.objects.filter(document__reversed_by__isnull=True)


def alive_lines() -> QuerySet[BillLine]:
    return BillLine.objects.filter(
        document__reversed_by__isnull=True, bill__document__reversed_by__isnull=True
    )


def alive_links() -> QuerySet[IssueBillLink]:
    return IssueBillLink.objects.filter(
        document__reversed_by__isnull=True,
        issue__posted_document__reversed_by__isnull=True,
        bill_line__document__reversed_by__isnull=True,
        bill_line__bill__document__reversed_by__isnull=True,
    )


def linked_quantity(line: BillLine) -> Decimal:
    total = alive_links().filter(bill_line=line).aggregate(total=Sum("quantity"))["total"]
    return total or Decimal(0)


def is_linked(issue: IssueDraft) -> bool:
    return alive_links().filter(issue=issue).exists()


def _lock_identity(source_type: str, book_key: str, number_key: str) -> None:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(%s, hashtext(%s))",
            [_BILL_LOCK_NAMESPACE, f"{source_type}|{book_key}|{number_key}"],
        )


def hold_documents(document_ids: list[uuid.UUID]) -> None:
    """FOR SHARE on the posted documents a new link relies on (a bill, its lines' documents, an
    issue); the caller then reads again what is alive. A reversal locks its original FOR UPDATE
    before it reads the original's dependents, so either it waits for this posting and then
    sees the new dependency (DEPENDENT_POSTINGS), or this posting waits for the reversal and
    then finds the document reversed. Ordered by id, so two holders cannot deadlock."""
    if not document_ids:
        return
    table = connection.ops.quote_name(PostedDocument._meta.db_table)
    with connection.cursor() as cursor:
        cursor.execute(
            f"SELECT id FROM {table} WHERE id = ANY(%s) ORDER BY id FOR SHARE",  # noqa: S608
            [sorted(set(document_ids))],
        )


def find_recorded(source_type: str, book: str, number: str) -> BillReference | None:
    return (
        alive_bills()
        .filter(
            source_type=source_type,
            book_key=reference_key(book),
            number_key=reference_key(number),
        )
        .select_related("document")
        .first()
    )


def _already(bill: BillReference) -> ClinicError:
    how = "captured with issue" if bill.captured_at_issue else "recorded as"
    return ClinicError(
        ErrorCode.VERSION_CONFLICT,
        f"Bill {bill.book} {bill.number} is already {how} {bill.document.number}.",
        field_errors={"number": ["Already recorded."]},
        suggested_next_action="Open the recorded bill; a mistaken entry is reversed in History.",
    )


# --- captured at issue time (called by the issue command) -------------------------------------


def capture_at_issue(
    posting: Posting,
    document: PostedDocument,
    issue: IssueDraft,
    *,
    book: str,
    number: str,
    bill_date: date,
) -> IssueBillLink:
    """Record or find bill ``book``/``number`` and link the issue's whole quantity to its line
    for the item, under the issue's document (full-capture mode)."""
    posting.require_own(document)
    book_key, number_key = reference_key(book), reference_key(number)
    _lock_identity("bill_book", book_key, number_key)

    def find() -> BillReference | None:
        return (
            alive_bills()
            .select_for_update(of=("self",))
            .filter(source_type="bill_book", book_key=book_key, number_key=number_key)
            .select_related("document")
            .first()
        )

    bill = find()
    if bill is not None:
        # Hold the bill's and its lines' documents against a reversal, then read again: a bill
        # reversed meanwhile is gone, and its number may be captured afresh.
        held = list(BillLine.objects.filter(bill=bill).values_list("document_id", flat=True))
        hold_documents([bill.document_id, *held])
        bill = find()
    quantity = issue.quantity_base
    if bill is None:
        bill = BillReference.objects.create(
            source_type="bill_book",
            book=book,
            book_key=book_key,
            number=number,
            number_key=number_key,
            page="",
            bill_date=bill_date,
            bill_type="ordinary",
            mode="full_capture",
            captured_at_issue=True,
            document=document,
            recorded_by=posting.ctx.actor,
            recorded_at=posting.ctx.at,
        )
        line = _add_line(bill, issue, document, line_no=1)
    else:
        if bill.mode == "count_derived":
            # Its lines are period lines for S05; an issue linked to one would take it out of
            # that set (S04 gate, G04-09).
            raise _invalid(
                f"Bill {bill.book} {bill.number} was entered as a count-derived period line; it "
                "is not linked to issues.",
                bill_number="Choose a pending reason instead.",
            )
        if bill.bill_type != "ordinary":
            raise _invalid(
                f"Bill {bill.book} {bill.number} is a missing-medicine bill; it belongs to a "
                "discrepancy case, not to an issue.",
                bill_number="Choose a pending reason instead.",
            )
        lines = list(alive_lines().filter(bill=bill, item_id=issue.item_id).order_by("line_no"))
        open_line = next(
            (ln for ln in lines if ln.quantity - linked_quantity(ln) >= quantity), None
        )
        if open_line is not None:
            line = open_line
            posting.depends_on(document, line.document, LINKS_BILL_LINE)
        elif not lines and bill.captured_at_issue:
            last = BillLine.objects.filter(bill=bill).aggregate(top=Max("line_no"))["top"] or 0
            line = _add_line(bill, issue, document, line_no=last + 1)
            posting.depends_on(document, bill.document, ADDS_TO_BILL)
        elif not lines:
            raise _invalid(
                f"Bill {bill.book} {bill.number} was recorded from the bill book without this "
                "medicine; check the bill, or choose a pending reason.",
                bill_number="This medicine is not on that bill.",
            )
        else:
            left = sum((ln.quantity - linked_quantity(ln) for ln in lines), Decimal(0))
            raise _invalid(
                f"Bill {bill.book} {bill.number} has only {left.normalize():f} "
                f"{issue.item.base_unit} of this medicine not yet linked.",
                bill_number="Check the bill, or choose a pending reason.",
            )
    return IssueBillLink.objects.create(
        issue=issue, bill_line=line, quantity=quantity, document=document
    )


def _add_line(
    bill: BillReference, issue: IssueDraft, document: PostedDocument, *, line_no: int
) -> BillLine:
    return BillLine.objects.create(
        bill=bill,
        line_no=line_no,
        item_id=issue.item_id,
        conversion_id=issue.conversion_id,
        entered_quantity=issue.entered_quantity,
        quantity=issue.quantity_base,
        document=document,
    )


# --- the bill-book entry draft (UI-18 to UI-20) -----------------------------------------------


def require_owner(model: type[Any], draft_id: object, user: User | None) -> None:
    """Someone else's draft answers like a missing one (FORBIDDEN) before anything about its
    status or version is said (review round 1). The creator never changes, so no lock."""
    if user is None or not model.objects.filter(pk=draft_id, created_by_id=user.pk).exists():
        raise ClinicError(ErrorCode.FORBIDDEN, NOT_VISIBLE)


def _own(authority: Authority, draft_id: object, version: int) -> BillEntryDraft:
    require_owner(BillEntryDraft, draft_id, authority.user)
    return drafts.lock_draft(BillEntryDraft, draft_id, version)


def pending_issue_for(issue_id: uuid.UUID | str) -> IssueDraft:
    """A posted, unreversed issue that is still waiting for a bill (not non-sale use)."""
    issue = (
        IssueDraft.objects.select_related("item", "posted_document")
        .filter(pk=issue_id, status="posted", posted_document__reversed_by__isnull=True)
        .first()
    )
    if issue is None:
        raise ClinicError(ErrorCode.FORBIDDEN, NOT_VISIBLE)
    if issue.pending_reason in ("", "non_sale"):
        raise _invalid("That issue does not wait for a bill.")
    if is_linked(issue):
        # No number here: the caller may hold only reference.record (review round 1).
        raise ClinicError(ErrorCode.VERSION_CONFLICT, "That issue already has its bill linked.")
    return issue


def before_every_period(issue: IssueDraft) -> bool:
    """Whether no reconciliation period can ever hold the issue's movement: no bounding count
    of the medicine has its cutoff before it at that location (S05's ``periods.window``), and
    none that did not cover the location started before it was posted. A later count cannot
    change that (its cutoff comes after); setting a count aside can only make it true."""
    from clinic.reconciliation.counts import bounding_counts
    from clinic.reconciliation.models import CountScope

    counts = bounding_counts(issue.item_id)
    for movement in StockMovement.objects.filter(document_id=issue.posted_document_id):
        covering = CountScope.objects.filter(count__in=counts, scope_id=movement.scope_id)
        if covering.filter(cutoff_sequence__lt=movement.sequence).exists():
            return False
        if (
            counts.exclude(pk__in=covering.values("count_id"))
            .filter(started_at__lt=movement.posted_at)
            .exists()
        ):
            return False
    return True


def bill_expected_for(issue: IssueDraft) -> bool:
    """Whether a bill may be entered for this pending issue (G05-23, D04-32; root gate PQ-02).

    An issue posted in full-capture mode, always. One posted in count-derived mode leaves the
    queue when the period that holds its movement is confirmed (``reconciliation.periods.
    released_issue_ids``), so its bill is a period line; but a movement before the medicine's
    first count lies in no period, and nothing would ever release it: such an issue takes its
    bill like a full-capture one."""
    return issue.posted_mode == "full_capture" or before_every_period(issue)


def require_full_capture_issue(issue: IssueDraft) -> None:
    """Refuse a bill entry for a pending issue that S05's period releases instead."""
    if not bill_expected_for(issue):
        raise _invalid("This issue was posted in count-derived mode: its bill is recorded as a "
                       "period line, and the issue leaves the list when its period is "
                       "confirmed.")  # fmt: skip


def _check_source(source_type: str, book: str, page: str, number: str) -> tuple[str, str, str]:
    if source_type not in BILL_SOURCE_NAMES:
        raise _invalid("Choose the bill book or another bill source.", source_type="Required.")
    cleaned = (
        fitted(book, 32, "book", "book"),
        fitted(page, 16, "page", "page"),
        fitted(number, 32, "number", "bill number"),
    )
    if not reference_key(cleaned[0]):
        raise _invalid("Enter the book (or the other source) as written.", book="Required.")
    if not reference_key(cleaned[2]):
        raise _invalid("Enter the bill number as written.", number="Required.")
    return cleaned


def start_entry(
    authority: Authority,
    *,
    source_type: str,
    book: str,
    page: str,
    number: str,
    for_issue: IssueDraft | None = None,
) -> BillEntryDraft:
    """Step 1: the source (no patient details are asked for or kept)."""
    authority.require(RECORD)
    book_text, page_text, number_text = _check_source(source_type, book, page, number)
    if for_issue is not None:
        for_issue = pending_issue_for(for_issue.pk)
        require_full_capture_issue(for_issue)
    existing = find_recorded(source_type, book_text, number_text)
    if existing is not None:
        raise _already(existing)
    with transaction.atomic():
        return BillEntryDraft.objects.create(
            created_by=actor(authority),
            created_at=authority.at,
            updated_at=authority.at,
            source_type=source_type,
            book=book_text,
            page=page_text,
            number=number_text,
            for_issue=for_issue,
        )


def edit_source(
    authority: Authority,
    draft_id: object,
    version: int,
    *,
    source_type: str,
    book: str,
    page: str,
    number: str,
) -> BillEntryDraft:
    authority.require(RECORD)
    book_text, page_text, number_text = _check_source(source_type, book, page, number)
    existing = find_recorded(source_type, book_text, number_text)
    if existing is not None:
        raise _already(existing)
    with transaction.atomic():
        draft = _own(authority, draft_id, version)
        draft.source_type, draft.book, draft.page, draft.number = (
            source_type,
            book_text,
            page_text,
            number_text,
        )
        drafts.save_edit(draft, at=authority.at, fields=["source_type", "book", "page", "number"])
    return draft


def set_details(
    authority: Authority, draft_id: object, version: int, *, bill_date: date, bill_type: str
) -> BillEntryDraft:
    """Step 2: the date written on the bill and its type."""
    authority.require(RECORD)
    if bill_type not in BILL_TYPE_NAMES:
        raise _invalid("Choose ordinary or missing-medicine.", bill_type="Required.")
    if bill_date > timezone.localdate(authority.at):
        raise _invalid("A bill date cannot be in the future.", bill_date="Too late.")
    with transaction.atomic():
        draft = _own(authority, draft_id, version)
        if draft.for_issue_id is not None and bill_type != "ordinary":
            raise _invalid(
                "A missing-medicine bill belongs to a discrepancy case, not to an issue.",
                bill_type="Ordinary for an issue.",
            )
        draft.bill_date, draft.bill_type = bill_date, bill_type
        drafts.save_edit(draft, at=authority.at, fields=["bill_date", "bill_type"])
    return draft


def add_entry_line(
    authority: Authority,
    draft_id: object,
    version: int,
    *,
    item: Item,
    conversion: UnitConversion | None,
    quantity: object,
) -> BillEntryDraftLine:
    """Step 3: one item line in exact base units (one line per item on a bill)."""
    from clinic.issuing.issues import to_base

    authority.require(RECORD)
    if conversion is not None and conversion.item_id != item.pk:
        raise _invalid("That pack belongs to another item.", quantity="Choose this item's pack.")
    entered, base = to_base(item, conversion, quantity)
    with transaction.atomic():
        draft = _own(authority, draft_id, version)
        if draft.lines.filter(item=item).exists():
            raise _invalid(
                "This medicine is already on the bill; remove that line to change it.",
                item="Already entered.",
            )
        last = draft.lines.aggregate(top=Max("line_no"))["top"] or 0
        line = BillEntryDraftLine.objects.create(
            draft=draft,
            line_no=last + 1,
            item=item,
            conversion=conversion,
            entered_quantity=entered,
            quantity_base=base,
            item_version=item.version,
        )
        drafts.save_edit(draft, at=authority.at, fields=[])
    return line


def remove_entry_line(
    authority: Authority, draft_id: object, version: int, *, line_id: int
) -> BillEntryDraft:
    authority.require(RECORD)
    with transaction.atomic():
        draft = _own(authority, draft_id, version)
        deleted, _ = draft.lines.filter(pk=line_id).delete()
        if not deleted:
            raise ClinicError(ErrorCode.FORBIDDEN, NOT_VISIBLE)
        drafts.save_edit(draft, at=authority.at, fields=[])
    return draft


def abandon_entry(
    authority: Authority, draft_id: object, version: int, *, reason: str
) -> BillEntryDraft:
    authority.require(RECORD)
    with transaction.atomic():
        draft = _own(authority, draft_id, version)
        drafts.abandon(draft, at=authority.at, reason=reason)
    return draft


# --- recording the entry (one kernel command) -------------------------------------------------


def _freeze_lines(posting: Posting, lines: list[BillEntryDraftLine]) -> None:
    """Items tier, in item order: each line's item is still at the version its base quantity
    was worked out under, and from now on its units (and the pack version used) never change,
    as when an issue or a receipt first uses them (S04 gate, G04-01)."""
    for line in sorted(lines, key=lambda ln: str(ln.item_id)):
        item = Item.objects.select_for_update(no_key=True).get(pk=line.item_id)
        if item.version != line.item_version:
            raise ClinicError(
                ErrorCode.VERSION_CONFLICT,
                f"The details of {item} changed after its line was entered; nothing was recorded.",
                field_errors={"item": ["Remove this line and add it again."]},
                suggested_next_action="Remove the line and add it again, then record.",
            )
        if line.conversion is not None:
            # A new pack version does not change the item's version; with the item locked
            # (``add_pack_version`` locks it too) the line's pack is checked to be still the
            # one in effect (S04 gate round 2, Y3).
            if line.conversion.pk not in {
                c.pk for c in current_conversions(item, posting.ctx.business_date)
            }:
                raise ClinicError(
                    ErrorCode.VERSION_CONFLICT,
                    f"The pack size of {item} changed after its line was entered; nothing was "
                    "recorded.",
                    field_errors={"item": ["Remove this line and add it again."]},
                    suggested_next_action="Remove the line and add it again, then record.",
                )
            freeze_conversion(line.conversion, at=posting.ctx.at)
        else:
            freeze_item_units(item, at=posting.ctx.at)


def record(ctx: CommandContext, *, key: object, draft_id: uuid.UUID | str, version: int) -> Outcome:
    """Post the recorder's own bill-book entry once: a bill reference with its lines, and in
    full-capture mode its link to the pending issue it was entered for. No stock, no money."""
    draft_uuid = uuid.UUID(str(draft_id))

    def body(posting: Posting) -> dict[str, Any]:
        from clinic.issuing.issues import current_mode, posting_mode

        require_owner(BillEntryDraft, draft_uuid, ctx.actor)
        draft = drafts.lock_draft(BillEntryDraft, draft_uuid, version)
        lines = list(draft.lines.select_related("item", "conversion").order_by("line_no"))
        if draft.bill_date is None or not draft.bill_type or not lines:
            raise _invalid("Enter the date, the type and at least one item line first.")
        if draft.bill_date > ctx.business_date:
            raise _invalid("A bill date cannot be in the future.", bill_date="Too late.")
        # A bill entered for a pending issue is a full-capture bill, as that issue was posted
        # (its posted_mode, checked below). Any other entry is a full-capture bill when every
        # line's medicine is in full capture, so an issue of such a medicine can cite it at the
        # counter (``capture_at_issue`` refuses a count-derived bill, G04-09); otherwise it
        # takes the clinic default, since one bill may carry medicines of both modes (G05-23,
        # D04-32; review P2-1).
        every_line_full = all(posting_mode(line.item) == "full_capture" for line in lines)
        mode = (
            "full_capture"
            if draft.for_issue_id is not None or every_line_full
            else (current_mode())
        )
        issue: IssueDraft | None = None
        if draft.for_issue_id is not None:
            if draft.bill_type != "ordinary":
                raise _invalid("A missing-medicine bill is never linked to an issue.")
            # Documents tier, after this draft: the issue row (posted, frozen) serializes links,
            # and its posted document is held against a reversal before it is read again.
            row = IssueDraft.objects.select_for_update().filter(pk=draft.for_issue_id).first()
            if row is not None and row.posted_document_id is not None:
                hold_documents([row.posted_document_id])
            issue = pending_issue_for(draft.for_issue_id)
            require_full_capture_issue(issue)
        book_key, number_key = reference_key(draft.book), reference_key(draft.number)
        _lock_identity(draft.source_type, book_key, number_key)
        existing = (
            alive_bills()
            .filter(source_type=draft.source_type, book_key=book_key, number_key=number_key)
            .select_related("document")
            .first()
        )
        if existing is not None:
            raise _already(existing)
        document = posting.open_document(
            BILL_ENTRY,
            source_kind=SOURCE_KIND,
            source_id=draft.pk,
            source_date=draft.bill_date,
            created_by=draft.created_by,
            reason=f"Bill {draft.book} {draft.number}",
        )
        _freeze_lines(posting, lines)
        bill = BillReference.objects.create(
            source_type=draft.source_type,
            book=draft.book,
            book_key=book_key,
            number=draft.number,
            number_key=number_key,
            page=draft.page,
            bill_date=draft.bill_date,
            bill_type=draft.bill_type,
            mode=mode,
            captured_at_issue=False,
            document=document,
            recorded_by=ctx.actor,
            recorded_at=ctx.at,
        )
        recorded = [
            BillLine.objects.create(
                bill=bill,
                line_no=line.line_no,
                item_id=line.item_id,
                conversion_id=line.conversion_id,
                entered_quantity=line.entered_quantity,
                quantity=line.quantity_base,
                document=document,
            )
            for line in lines
        ]
        linked = ""
        if issue is not None:
            match = next((ln for ln in recorded if ln.item_id == issue.item_id), None)
            if match is None or match.quantity < issue.quantity_base:
                raise _invalid(
                    "The bill must have a line for the issued medicine with at least the issued "
                    "quantity.",
                    item="Add the issued medicine and quantity.",
                )
            IssueBillLink.objects.create(
                issue=issue, bill_line=match, quantity=issue.quantity_base, document=document
            )
            if issue.posted_document is None:
                raise RuntimeError("A pending issue is always posted.")
            posting.depends_on(document, issue.posted_document, LINKS_ISSUE)
            linked = issue.posted_document.number
        posting.checkpoint("after_references")
        drafts.mark_posted(draft, document, at=ctx.at)
        return {
            "bill": f"{draft.book} {draft.number}",
            "bill_type": draft.bill_type,
            "lines": len(recorded),
            "mode": mode,
            "linked_issue": linked,
            "stock_effect": "none",
            "financial_effect": "none",
        }

    return run_command(
        ctx,
        operation=OPERATION,
        key=key,
        payload={"draft": draft_uuid, "version": version},
        capabilities=(RECORD,),
        classification="stock",
        body=body,
    )


def bills_in(start: date, end: date) -> QuerySet[BillReference]:
    """Bills dated in [start, end] that are not void, newest first."""
    return (
        alive_bills()
        .filter(bill_date__gte=start, bill_date__lte=end)
        .select_related("document")
        .order_by("-bill_date", "-recorded_at", "id")
    )


_QUANTITY: Final[DecimalField[Decimal, Decimal]] = DecimalField(max_digits=20, decimal_places=6)


def unlinked_period_lines() -> QuerySet[BillLine]:
    """Ordinary bill lines with some quantity not linked to a live issue, each annotated with
    that remainder as ``unlinked`` (base units): period lines for S05 (count-derived), and
    full-capture lines not yet, or only partly, linked to issues. A line linked for part of its
    quantity stays here with the rest (S04 gate, G04-08)."""
    linked = (
        alive_links()
        .filter(bill_line=OuterRef("pk"))
        .values("bill_line")
        .annotate(total=Sum("quantity"))
        .values("total")
    )
    remainder = ExpressionWrapper(
        F("quantity")
        - Coalesce(
            Subquery(linked, output_field=_QUANTITY), Value(Decimal(0)), output_field=_QUANTITY
        ),
        output_field=_QUANTITY,
    )
    return (
        alive_lines()
        .filter(bill__bill_type="ordinary")
        .annotate(unlinked=remainder)
        .filter(unlinked__gt=0)
    )
