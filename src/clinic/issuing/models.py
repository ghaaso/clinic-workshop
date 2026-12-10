"""Issuing tables (S04): issue drafts, the bill reference registry, pending-list owners.

An issue is a draft (``IssueDraft``) until its post command consumes stock through the S02
ledger under an ``ISS-`` document; the posted draft is then frozen (migration 0002) and is the
record of what was issued, why and with what reference. The movements and layer allocations
of its document are the record of which batches and receipt layers it consumed.

A bill reference is a link to a bill, not proof of stock entry or cash receipt (contracts,
vocabulary). It is a handwritten bill-book entry (book, number, page) or another bill source,
with a date, a type (ordinary or missing-medicine) and item lines in exact base quantities. It
never holds patient details: there is no field for them. A bill is recorded either by a
bill-book entry (``BIL-`` document, UI-18 to UI-20) or captured at issue time in full-capture
mode (under the issue's own document). Bill references, their lines and links are append-only;
a row whose recording document is reversed is void (derived, never edited).

An issue without a bill carries one of four fixed pending reasons and stays in the pending
queue until a bill line is linked to it; a non-sale use carries the reason "non-sale use with
purpose" and is never linked to a bill.
"""

from __future__ import annotations

import uuid
from typing import Any, ClassVar, Final

from django.conf import settings
from django.db import models
from django.db.models import Q

from clinic.catalogue.models import Item, UnitConversion
from clinic.inventory.models import Batch, Location
from clinic.operations.models import DraftDocument, PostedDocument

MODES: Final = [("full_capture", "Full capture"), ("count_derived", "Count-derived")]
MODE_NAMES: Final = [name for name, _ in MODES]
# The clinic's REPORTED practice is count-derived usage with bills checked afterwards (Q-02,
# Q-16); full capture at handover is a change of practice to test in the walkthrough. PROPOSED.
DEFAULT_MODE: Final = "count_derived"

PURPOSES: Final = [
    ("dispense", "Counter issue (dispensed)"),
    ("clinic_use", "Non-sale use in the clinic"),
    ("other_approved", "Other approved non-sale use"),
]
PURPOSE_NAMES: Final = [name for name, _ in PURPOSES]
NON_SALE: Final = frozenset({"clinic_use", "other_approved"})

# The fixed list of pending reasons (notebook amendment, PROPOSED 2026-11-01). Nothing else.
PENDING_REASONS: Final = [
    ("bill_later", "Bill to be written later"),
    ("other_writer", "Bill written by another person"),
    ("non_sale", "Non-sale use with purpose"),
    ("unknown", "Unknown"),
]
PENDING_REASON_NAMES: Final = [name for name, _ in PENDING_REASONS]
BILL_SOURCES: Final = [("bill_book", "Handwritten bill book"), ("external", "Other bill source")]
BILL_SOURCE_NAMES: Final = [name for name, _ in BILL_SOURCES]
BILL_TYPES: Final = [("ordinary", "Ordinary"), ("missing_medicine", "Missing-medicine")]
BILL_TYPE_NAMES: Final = [name for name, _ in BILL_TYPES]


class IssuingSettings(models.Model):
    """The clinic-level default reconciliation mode (one row). PROPOSED until S05 adds the
    per-item mode, which is changed only at a count boundary."""

    id = models.PositiveSmallIntegerField(primary_key=True, default=1)
    default_mode = models.CharField(max_length=16, choices=MODES, default=DEFAULT_MODE)
    version = models.PositiveIntegerField(default=1)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    updated_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(condition=Q(id=1), name="issuing_settings_singleton"),
            models.CheckConstraint(
                condition=Q(default_mode__in=MODE_NAMES), name="issuing_settings_mode"
            ),
        ]

    def __str__(self) -> str:
        return f"default mode {self.default_mode}"


class IssueDraft(DraftDocument):
    """An issue of one item from the usable pharmacy location, entered in two steps.

    Step 1: item, quantity (entered in a pack or the base unit, converted exactly), and either
    the FEFO suggestion (``batch`` empty) or an explicit batch with a reason. Step 2: purpose,
    bill reference (full capture only) or a pending reason, and when it happened. Posting
    consumes stock FEFO (or the chosen batch) and freezes the draft.
    """

    item = models.ForeignKey(Item, on_delete=models.PROTECT, related_name="+")
    # The item's version when step 1 was saved: posting refuses if the item changed since.
    item_version = models.PositiveIntegerField()
    location = models.ForeignKey(Location, on_delete=models.PROTECT, related_name="+")
    conversion = models.ForeignKey(
        UnitConversion, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    entered_quantity = models.DecimalField(max_digits=20, decimal_places=6)
    quantity_base = models.DecimalField(max_digits=20, decimal_places=6)
    # An explicit batch chosen instead of the FEFO suggestion, with its reason.
    batch = models.ForeignKey(
        Batch, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    override_reason = models.CharField(max_length=120, blank=True)
    purpose = models.CharField(max_length=16, choices=PURPOSES, blank=True)
    purpose_note = models.CharField(max_length=120, blank=True)
    # Full capture: the bill's book and number as written, captured at issue time.
    bill_book = models.CharField(max_length=32, blank=True)
    bill_number = models.CharField(max_length=32, blank=True)
    pending_reason = models.CharField(max_length=16, choices=PENDING_REASONS, blank=True)
    occurred_at = models.DateTimeField(null=True, blank=True)
    # One operation key per draft: every page showing the post action sends the same key, so a
    # resubmission after a lost response replays instead of posting again.
    post_key = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    # The clinic default mode when the issue was posted (blank until then).
    posted_mode = models.CharField(max_length=16, choices=MODES, blank=True)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(
                condition=Q(status__in=["draft", "posted", "abandoned"]),
                name="issuing_issue_status",
            ),
            models.CheckConstraint(
                condition=(Q(status="posted") & Q(posted_document__isnull=False))
                | (~Q(status="posted") & Q(posted_document__isnull=True)),
                name="issuing_issue_posted_link",
            ),
            models.CheckConstraint(
                condition=Q(entered_quantity__gt=0) & Q(quantity_base__gt=0),
                name="issuing_issue_quantity_positive",
            ),
            # An override names its reason; the FEFO suggestion needs none.
            models.CheckConstraint(
                condition=(Q(batch__isnull=True) & Q(override_reason=""))
                | (Q(batch__isnull=False) & ~Q(override_reason="")),
                name="issuing_issue_override_reason",
            ),
            models.CheckConstraint(
                condition=Q(purpose="") | Q(purpose__in=PURPOSE_NAMES),
                name="issuing_issue_purpose_valid",
            ),
            models.CheckConstraint(
                condition=Q(pending_reason="") | Q(pending_reason__in=PENDING_REASON_NAMES),
                name="issuing_issue_reason_valid",
            ),
            models.CheckConstraint(
                condition=Q(posted_mode="") | Q(posted_mode__in=MODE_NAMES),
                name="issuing_issue_mode_valid",
            ),
            # A bill reference or a pending reason, never both.
            models.CheckConstraint(
                condition=Q(bill_number="") | Q(pending_reason=""),
                name="issuing_issue_bill_or_reason",
            ),
            models.CheckConstraint(
                condition=(Q(bill_number="") & Q(bill_book=""))
                | (~Q(bill_number="") & ~Q(bill_book="")),
                name="issuing_issue_bill_book_and_number",
            ),
            # Non-sale use names its purpose and is pending "non-sale use"; a dispensed issue
            # never takes that reason.
            models.CheckConstraint(
                condition=~Q(purpose__in=sorted(NON_SALE))
                | (~Q(purpose_note="") & Q(pending_reason="non_sale")),
                name="issuing_issue_non_sale_purpose",
            ),
            models.CheckConstraint(
                condition=~Q(purpose="dispense") | ~Q(pending_reason="non_sale"),
                name="issuing_issue_dispense_reason",
            ),
            models.CheckConstraint(
                condition=~Q(status="posted")
                | (
                    ~Q(purpose="")
                    & Q(occurred_at__isnull=False)
                    & ~Q(posted_mode="")
                    & (~Q(bill_number="") | ~Q(pending_reason=""))
                ),
                name="issuing_issue_posted_complete",
            ),
        ]
        indexes: ClassVar[list[Any]] = [
            models.Index(fields=["status", "created_by"], name="issuing_issue_status_maker"),
        ]

    def __str__(self) -> str:
        return f"issue draft {self.pk} ({self.status})"


class BillReference(models.Model):
    """One bill as written: book (or other source), number, page, date and type.

    Recorded by ``document`` (a bill-book entry, or the issue that captured it); void when that
    document is reversed. The same book and number is recorded once among bills that are not
    void (checked under an advisory lock, since void is derived from the reversal).
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    source_type = models.CharField(max_length=12, choices=BILL_SOURCES)
    book = models.CharField(max_length=32)
    book_key = models.CharField(max_length=32, editable=False)
    number = models.CharField(max_length=32)
    number_key = models.CharField(max_length=32, editable=False)
    page = models.CharField(max_length=16, blank=True)
    bill_date = models.DateField()
    bill_type = models.CharField(max_length=20, choices=BILL_TYPES)
    # The clinic default mode when recorded: count-derived lines are period lines for S05.
    mode = models.CharField(max_length=16, choices=MODES)
    captured_at_issue = models.BooleanField(default=False)
    document = models.OneToOneField(PostedDocument, on_delete=models.PROTECT, related_name="+")
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    recorded_at = models.DateTimeField()

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(
                condition=Q(source_type__in=BILL_SOURCE_NAMES), name="issuing_bill_source_valid"
            ),
            models.CheckConstraint(
                condition=Q(bill_type__in=BILL_TYPE_NAMES), name="issuing_bill_type_valid"
            ),
            models.CheckConstraint(condition=Q(mode__in=MODE_NAMES), name="issuing_bill_mode"),
            models.CheckConstraint(
                condition=~Q(book_key="") & ~Q(number_key=""), name="issuing_bill_has_identity"
            ),
            # A missing-medicine bill belongs to a discrepancy case, never to an issue.
            models.CheckConstraint(
                condition=~Q(captured_at_issue=True) | Q(bill_type="ordinary"),
                name="issuing_bill_captured_is_ordinary",
            ),
        ]
        indexes: ClassVar[list[Any]] = [
            models.Index(fields=["book_key", "number_key"], name="issuing_bill_identity"),
            models.Index(fields=["bill_date", "id"], name="issuing_bill_date"),
        ]

    def __str__(self) -> str:
        return f"bill {self.book} {self.number}"


class BillLine(models.Model):
    """One item line of a bill, in exact base units (no price, no patient)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    bill = models.ForeignKey(BillReference, on_delete=models.PROTECT, related_name="lines")
    line_no = models.PositiveIntegerField()
    item = models.ForeignKey(Item, on_delete=models.PROTECT, related_name="+")
    conversion = models.ForeignKey(
        UnitConversion, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    entered_quantity = models.DecimalField(max_digits=20, decimal_places=6)
    quantity = models.DecimalField(max_digits=20, decimal_places=6)
    # The document that added the line: the bill's own, or a later issue that captured it.
    document = models.ForeignKey(PostedDocument, on_delete=models.PROTECT, related_name="+")

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.UniqueConstraint(fields=["bill", "line_no"], name="issuing_bill_line_unique"),
            models.CheckConstraint(
                condition=Q(quantity__gt=0) & Q(entered_quantity__gt=0),
                name="issuing_bill_line_positive",
            ),
        ]
        indexes: ClassVar[list[Any]] = [
            models.Index(fields=["item", "bill"], name="issuing_bill_line_item"),
        ]
        ordering: ClassVar[list[str]] = ["bill", "line_no"]

    def __str__(self) -> str:
        return f"{self.quantity} of {self.item_id} on {self.bill_id}"


class IssueBillLink(models.Model):
    """A posted issue linked to a bill line for its quantity; made by ``document`` (the issue
    itself at capture, or a later bill-book entry for a pending issue), void when that document
    or the issue's own is reversed."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    issue = models.ForeignKey(IssueDraft, on_delete=models.PROTECT, related_name="links")
    bill_line = models.ForeignKey(BillLine, on_delete=models.PROTECT, related_name="links")
    quantity = models.DecimalField(max_digits=20, decimal_places=6)
    document = models.ForeignKey(PostedDocument, on_delete=models.PROTECT, related_name="+")

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(condition=Q(quantity__gt=0), name="issuing_link_positive"),
        ]
        indexes: ClassVar[list[Any]] = [
            models.Index(fields=["issue"], name="issuing_link_issue"),
            models.Index(fields=["bill_line"], name="issuing_link_line"),
        ]

    def __str__(self) -> str:
        return f"{self.issue_id} -> {self.bill_line_id}"


class BillEntryDraft(DraftDocument):
    """A bill-book entry in three steps (UI-18 source, UI-19 details, UI-20 item lines).

    ``for_issue``: a posted, pending issue the bill is entered for (full capture only); posting
    the entry links the matching line to it. In count-derived mode bills are period lines,
    recorded independently of issues.
    """

    source_type = models.CharField(max_length=12, choices=BILL_SOURCES)
    book = models.CharField(max_length=32)
    page = models.CharField(max_length=16, blank=True)
    number = models.CharField(max_length=32)
    bill_date = models.DateField(null=True, blank=True)
    bill_type = models.CharField(max_length=20, choices=BILL_TYPES, blank=True)
    for_issue = models.ForeignKey(
        IssueDraft, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    post_key = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(
                condition=Q(status__in=["draft", "posted", "abandoned"]),
                name="issuing_bill_entry_status",
            ),
            models.CheckConstraint(
                condition=(Q(status="posted") & Q(posted_document__isnull=False))
                | (~Q(status="posted") & Q(posted_document__isnull=True)),
                name="issuing_bill_entry_posted_link",
            ),
            models.CheckConstraint(
                condition=Q(source_type__in=BILL_SOURCE_NAMES),
                name="issuing_bill_entry_source",
            ),
            models.CheckConstraint(
                condition=Q(bill_type="") | Q(bill_type__in=BILL_TYPE_NAMES),
                name="issuing_bill_entry_type",
            ),
            models.CheckConstraint(
                condition=~Q(status="posted") | (Q(bill_date__isnull=False) & ~Q(bill_type="")),
                name="issuing_bill_entry_posted_complete",
            ),
        ]

    def __str__(self) -> str:
        return f"bill entry {self.book} {self.number} ({self.status})"


class BillEntryDraftLine(models.Model):
    draft = models.ForeignKey(BillEntryDraft, on_delete=models.PROTECT, related_name="lines")
    line_no = models.PositiveIntegerField()
    item = models.ForeignKey(Item, on_delete=models.PROTECT, related_name="+")
    conversion = models.ForeignKey(
        UnitConversion, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    entered_quantity = models.DecimalField(max_digits=20, decimal_places=6)
    quantity_base = models.DecimalField(max_digits=20, decimal_places=6)
    # The item version the base quantity was worked out under; recording refuses a line whose
    # item changed since (S04 gate, G04-01).
    item_version = models.PositiveIntegerField(default=0)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.UniqueConstraint(
                fields=["draft", "line_no"], name="issuing_bill_entry_line_unique"
            ),
            models.UniqueConstraint(fields=["draft", "item"], name="issuing_bill_entry_item_once"),
            models.CheckConstraint(
                condition=Q(quantity_base__gt=0) & Q(entered_quantity__gt=0),
                name="issuing_bill_entry_line_positive",
            ),
        ]
        ordering: ClassVar[list[str]] = ["draft", "line_no"]

    def __str__(self) -> str:
        return f"line {self.line_no} of {self.draft_id}"


class PendingOwner(models.Model):
    """Who owns the end-of-day pending list of a business date (UI-16). Changing the owner is
    audited; the owner is a named person, not a role."""

    day = models.DateField(unique=True)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    assigned_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    assigned_at = models.DateTimeField()
    version = models.PositiveIntegerField(default=1)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(condition=Q(version__gte=1), name="issuing_owner_version"),
        ]

    def __str__(self) -> str:
        return f"{self.day}: {self.owner_id}"
