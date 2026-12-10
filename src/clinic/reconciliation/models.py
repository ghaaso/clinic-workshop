"""Reconciliation tables (S05): counts with their gates and observations.

A count covers one medicine across all its batches at every active location, usable and held
(notebook amendment, PROPOSED). Starting it sets the count gate on each of the item's stock
scopes and snapshots the committed balances and scope sequences (the cutoff); ordinary postings
to a gated scope then get COUNT_IN_PROGRESS. Observations are entered as draft lines (blank is
uncounted, zero is counted zero) with the method (counted by or reported by a named person),
and saved once by the kernel command ``count.save`` under a ``CNT`` document, which releases
the gates. From then on the count and its lines never change (migration guards): the
observation is immutable, and a correction is a separate adjustment document.

Counts reuse S02's draft lifecycle: ``draft`` is counting (gate held), ``posted`` is observed,
``abandoned`` is cancelled (gate released, reason kept).
"""

from __future__ import annotations

import uuid
from typing import Any, ClassVar, Final

from django.conf import settings
from django.db import models
from django.db.models import F, Q

from clinic.catalogue.models import Item
from clinic.inventory.models import Batch, Location, StockScope
from clinic.issuing.models import BillLine
from clinic.operations.models import DraftDocument, PostedDocument

METHODS: Final = [("counted_by", "Counted by"), ("reported_by", "Reported by")]
METHOD_NAMES: Final = [name for name, _ in METHODS]
MODES: Final = [("full_capture", "Full capture"), ("count_derived", "Count-derived")]
MODE_NAMES: Final = [name for name, _ in MODES]


class Count(DraftDocument):
    """One count of one medicine at every active location."""

    item = models.ForeignKey(Item, on_delete=models.PROTECT, related_name="+")
    started_at = models.DateTimeField()
    # The observation's instant, also the CNT document's event time: when the observations were
    # saved, or for S10's opening count the last instant of its cutoff day (G10-20, RR-4).
    observed_at = models.DateTimeField(null=True, blank=True)
    # The item's reconciliation mode when the observations were saved: the mode of the period
    # this count opens (a mode changes only at a count boundary).
    mode = models.CharField(max_length=16, choices=MODES, blank=True)
    # A second press of "Start count" with the same key returns the same count.
    start_key = models.UUIDField(unique=True)
    # One posting key for saving the observations, for the draft's whole life (S04 pattern).
    post_key = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(
                condition=Q(status__in=["draft", "posted", "abandoned"]),
                name="reconciliation_count_status",
            ),
            models.CheckConstraint(
                condition=(Q(status="posted") & Q(posted_document__isnull=False))
                | (~Q(status="posted") & Q(posted_document__isnull=True)),
                name="reconciliation_count_posted_link",
            ),
            models.CheckConstraint(
                condition=~Q(status="posted")
                | (Q(observed_at__isnull=False) & Q(mode__in=MODE_NAMES)),
                name="reconciliation_count_observed",
            ),
            # One count in progress per item (the gates also refuse a second one).
            models.UniqueConstraint(
                fields=["item"], condition=Q(status="draft"), name="reconciliation_count_one_open"
            ),
        ]
        indexes: ClassVar[list[Any]] = [
            models.Index(
                fields=["item", "status", "observed_at"], name="reconciliation_count_item"
            ),
        ]

    def __str__(self) -> str:
        return f"count {self.pk} of {self.item_id} ({self.status})"


class CountScope(models.Model):
    """One gated stock scope (item at a location) of a count, with its cutoff: the scope's last
    committed movement sequence when the gate was set. Movements with a higher sequence came
    after the cutoff. Immutable."""

    count = models.ForeignKey(Count, on_delete=models.PROTECT, related_name="scopes")
    scope = models.ForeignKey(StockScope, on_delete=models.PROTECT, related_name="+")
    location = models.ForeignKey(Location, on_delete=models.PROTECT, related_name="+")
    cutoff_sequence = models.BigIntegerField()

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.UniqueConstraint(fields=["count", "scope"], name="reconciliation_scope_once"),
            models.CheckConstraint(
                condition=Q(cutoff_sequence__gte=0), name="reconciliation_scope_cutoff"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.count_id} at {self.location_id} through {self.cutoff_sequence}"


class CountLine(models.Model):
    """One batch at one location: the book quantity at the cutoff and the observation.

    ``observed_quantity`` NULL is uncounted, 0 is counted zero. A batch the snapshot did not
    list (no stock recorded at the cutoff) may be added as found stock, with a book quantity of
    zero and an observation. The snapshot fields never change; the observation changes only
    while the count is in progress, and nothing changes once it is saved (migration guards).
    """

    count = models.ForeignKey(Count, on_delete=models.PROTECT, related_name="lines")
    line_no = models.PositiveIntegerField()
    batch = models.ForeignKey(Batch, on_delete=models.PROTECT, related_name="+")
    location = models.ForeignKey(Location, on_delete=models.PROTECT, related_name="+")
    book_quantity = models.DecimalField(max_digits=20, decimal_places=6)
    in_snapshot = models.BooleanField(default=True)
    observed_quantity = models.DecimalField(max_digits=20, decimal_places=6, null=True, blank=True)
    method = models.CharField(max_length=12, choices=METHODS, blank=True)
    observer_name = models.CharField(max_length=80, blank=True)
    entered_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    entered_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.UniqueConstraint(
                fields=["count", "batch", "location"], name="reconciliation_line_once"
            ),
            models.UniqueConstraint(fields=["count", "line_no"], name="reconciliation_line_no"),
            models.CheckConstraint(
                condition=Q(book_quantity__gte=0), name="reconciliation_line_book"
            ),
            models.CheckConstraint(
                condition=Q(observed_quantity__isnull=True) | Q(observed_quantity__gte=0),
                name="reconciliation_line_observed",
            ),
            # An observation names how it was obtained and by whom; uncounted names nobody.
            models.CheckConstraint(
                condition=(Q(observed_quantity__isnull=True) & Q(method="") & Q(observer_name=""))
                | (
                    Q(observed_quantity__isnull=False)
                    & Q(method__in=METHOD_NAMES)
                    & ~Q(observer_name="")
                ),
                name="reconciliation_line_method",
            ),
            # A found batch (not in the snapshot) is listed only with its observation.
            models.CheckConstraint(
                condition=Q(in_snapshot=True)
                | (Q(book_quantity=0) & Q(observed_quantity__isnull=False)),
                name="reconciliation_line_found",
            ),
        ]
        ordering: ClassVar[list[str]] = ["count", "line_no"]

    def __str__(self) -> str:
        return f"line {self.line_no} of {self.count_id}"


# Adjustment reasons. Count reasons apply a count's differences; the others are reviewed
# decreases outside a count (UI-13). Returns and supplier dispatches are never adjustments.
COUNT_REASONS: Final = [
    ("count_correction", "Count correction (cause unresolved)"),
    ("count_derived_usage", "Count-derived usage (bill-linked)"),
]
NON_COUNT_REASONS: Final = [
    ("expiry_disposal", "Expiry disposal"),
    ("damage_after_acceptance", "Damage after acceptance"),
    ("other_approved", "Other approved removal"),
]
COUNT_REASON_NAMES: Final = [name for name, _ in COUNT_REASONS]
NON_COUNT_REASON_NAMES: Final = [name for name, _ in NON_COUNT_REASONS]
REASON_TEXT: Final = dict(COUNT_REASONS + NON_COUNT_REASONS)


class AdjustmentDraft(DraftDocument):
    """A maker's proposed decrease outside a count (UI-13): reason code, one batch at one
    location, the quantity removed and the evidence. Another ``stock.adjust`` holder posts it
    as an ``ADJ`` document; the maker cannot. Never a return, never an issue, no money."""

    reason_code = models.CharField(max_length=32, choices=NON_COUNT_REASONS)
    batch = models.ForeignKey(Batch, on_delete=models.PROTECT, related_name="+")
    location = models.ForeignKey(Location, on_delete=models.PROTECT, related_name="+")
    quantity = models.DecimalField(max_digits=20, decimal_places=6)
    evidence = models.CharField(max_length=200)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(
                condition=Q(status__in=["draft", "posted", "abandoned"]),
                name="reconciliation_adjustment_status",
            ),
            models.CheckConstraint(
                condition=(Q(status="posted") & Q(posted_document__isnull=False))
                | (~Q(status="posted") & Q(posted_document__isnull=True)),
                name="reconciliation_adjustment_posted_link",
            ),
            models.CheckConstraint(
                condition=Q(reason_code__in=NON_COUNT_REASON_NAMES),
                name="reconciliation_adjustment_reason",
            ),
            models.CheckConstraint(
                condition=Q(quantity__gt=0), name="reconciliation_adjustment_quantity"
            ),
            models.CheckConstraint(
                condition=~Q(evidence=""), name="reconciliation_adjustment_evidence"
            ),
        ]

    def __str__(self) -> str:
        return f"adjustment draft {self.pk} ({self.status})"


class CountSetAside(models.Model):
    """A saved count the reviewer sets aside (a stale or mistaken observation): it no longer
    bounds a period, so the next count closes the period that opened before it. Only the item's
    latest count, and only while nothing was posted from it. Append-only."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    count = models.OneToOneField(Count, on_delete=models.PROTECT, related_name="set_aside")
    reason = models.CharField(max_length=200)
    set_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    set_at = models.DateTimeField()

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(condition=~Q(reason=""), name="reconciliation_setaside_reason"),
        ]

    def __str__(self) -> str:
        return f"count {self.count_id} set aside"


class ReconciliationPeriod(models.Model):
    """One medicine from one observed count to the next (A15, PROPOSED). Created when the
    closing count is saved; its figures are computed from the two immutable observations and
    the movements between their cutoffs, so they never need storing. The period's mode is the
    mode recorded on its opening count (a mode changes only at a count boundary)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    item = models.ForeignKey(Item, on_delete=models.PROTECT, related_name="+")
    opening_count = models.ForeignKey(Count, on_delete=models.PROTECT, related_name="+")
    closing_count = models.OneToOneField(Count, on_delete=models.PROTECT, related_name="closes")
    mode = models.CharField(max_length=16, choices=MODES)
    created_at = models.DateTimeField()

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(
                condition=~Q(opening_count=F("closing_count")), name="reconciliation_period_two"
            ),
            models.CheckConstraint(
                condition=Q(mode__in=MODE_NAMES), name="reconciliation_period_mode"
            ),
        ]
        indexes: ClassVar[list[Any]] = [
            models.Index(fields=["item", "created_at"], name="reconciliation_period_item"),
        ]

    def __str__(self) -> str:
        return f"period of {self.item_id} closing {self.closing_count_id}"


SIDES: Final = [("before", "Period ending that day"), ("after", "Period starting that day")]


class BoundaryAssignment(models.Model):
    """A bill line dated on a count day, assigned by the reviewer to the period that ends with
    that count (``before``) or the one that starts with it (``after``). Posted once per line
    under a ``BLA`` document that depends on the bill's documents, so the bill cannot then be
    reversed silently (DEPENDENT_POSTINGS). Append-only; a line is assigned at most once."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    bill_line = models.OneToOneField(BillLine, on_delete=models.PROTECT, related_name="+")
    count = models.ForeignKey(Count, on_delete=models.PROTECT, related_name="+")
    side = models.CharField(max_length=8, choices=SIDES)
    document = models.ForeignKey(PostedDocument, on_delete=models.PROTECT, related_name="+")

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(
                condition=Q(side__in=["before", "after"]), name="reconciliation_boundary_side"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.bill_line_id} {self.side} {self.count_id}"


class PeriodReview(models.Model):
    """A reviewer's acknowledgement of a complete period (``RCN`` document). Reversing that
    document reopens the review; a new acknowledgement is a new row. Append-only."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    period = models.ForeignKey(ReconciliationPeriod, on_delete=models.PROTECT, related_name="+")
    document = models.OneToOneField(PostedDocument, on_delete=models.PROTECT, related_name="+")
    note = models.CharField(max_length=200, blank=True)

    def __str__(self) -> str:
        return f"review of {self.period_id}"


# Variance cases (T07; notebook section 4.3, PROPOSED). The lists are neutral: no theft, loss,
# liability, payer or staff-fault category exists, and nothing here links to pay.
CASE_STATES: Final = [
    ("open", "Open"),
    ("in_review", "In review"),
    ("resolved", "Resolved"),
    ("closed_unexplained", "Closed unexplained"),
]
CASE_STATE_NAMES: Final = [name for name, _ in CASE_STATES]
CASE_SOURCES: Final = [("period", "Period reconciliation line"), ("count", "Count line")]
CAUSES: Final = [
    ("bill_not_written", "Bill not written at handover"),
    ("bill_missing_or_misdated", "Bill written but missing or misdated"),
    ("unrecorded_movement", "Unrecorded receipt, return or expiry"),
    ("count_error", "Count error"),
    ("wrong_item", "Wrong item or strength"),
    ("other", "Other (described)"),
    ("unknown", "Unknown"),
]
CAUSE_NAMES: Final = [name for name, _ in CAUSES]
CAUSE_STATUSES: Final = [
    ("unknown", "Unknown"),
    ("reported", "Reported"),
    ("supported", "Supported"),
]
BILL_TRACKS: Final = [
    ("undecided", "Not yet decided"),
    ("none", "No bill needed"),
    ("linked", "Missing-medicine bill linked"),
    ("not_prepared", "Not prepared (reason given)"),
]
CASH_EXPLANATIONS: Final = [
    ("collected_without_bill", "Collected earlier without a bill"),
    ("collected_at_follow_up", "Collected at follow-up"),
    ("not_collected", "Not collected"),
    ("unknown", "Unknown"),
]
CASH_NAMES: Final = [name for name, _ in CASH_EXPLANATIONS]
EVENT_KINDS: Final = [
    ("opened", "Opened"),
    ("notified", "Notified"),
    ("owner", "Owner set"),
    ("review", "Review started"),
    ("bill_link", "Bill linked"),
    ("bill_track", "Bill track set"),
    ("cash_explanation", "Cash explanation reported"),
    ("cash_link", "Cash record linked"),
    ("cause", "Cause recorded"),
    ("closed", "Closed"),
]


class DiscrepancyCase(models.Model):
    """One difference to follow up: a period reconciliation line (one case per period) or a
    first count's line. Quantity, bill and cash are independent tracks; the cause is unknown,
    reported or supported by linked evidence. A missing-medicine bill or a cash record alone
    never resolves a case: RESOLVED needs a supported cause, otherwise the case is closed
    unexplained with a reason (database guard below and in migration 0005)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    number = models.CharField(max_length=16, unique=True)
    item = models.ForeignKey(Item, on_delete=models.PROTECT, related_name="+")
    source = models.CharField(max_length=8, choices=CASE_SOURCES)
    period = models.OneToOneField(
        ReconciliationPeriod, on_delete=models.PROTECT, null=True, blank=True, related_name="case"
    )
    count = models.ForeignKey(Count, on_delete=models.PROTECT, related_name="+")
    outcome = models.CharField(max_length=16)
    # The figures when the case opened (the period read model, or the count's differences).
    figures = models.JSONField(default=dict)
    quantity = models.DecimalField(max_digits=20, decimal_places=6)
    status = models.CharField(max_length=20, choices=CASE_STATES, default="open")
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    bill_track = models.CharField(max_length=12, choices=BILL_TRACKS, default="undecided")
    bill_note = models.CharField(max_length=200, blank=True)
    cash_explanation = models.CharField(max_length=24, choices=CASH_EXPLANATIONS, blank=True)
    cause = models.CharField(max_length=24, choices=CAUSES, default="unknown")
    cause_status = models.CharField(max_length=10, choices=CAUSE_STATUSES, default="unknown")
    cause_note = models.CharField(max_length=200, blank=True)
    evidence_document = models.ForeignKey(
        PostedDocument, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    closure_reason = models.CharField(max_length=200, blank=True)
    opened_at = models.DateTimeField()
    opened_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    closed_at = models.DateTimeField(null=True, blank=True)
    closed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    version = models.PositiveIntegerField(default=1)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(
                condition=Q(status__in=CASE_STATE_NAMES), name="reconciliation_case_status"
            ),
            models.CheckConstraint(
                condition=Q(cause__in=CAUSE_NAMES), name="reconciliation_case_cause"
            ),
            models.CheckConstraint(
                condition=Q(cash_explanation="") | Q(cash_explanation__in=CASH_NAMES),
                name="reconciliation_case_cash",
            ),
            models.CheckConstraint(
                condition=(Q(source="period") & Q(period__isnull=False))
                | (Q(source="count") & Q(period__isnull=True)),
                name="reconciliation_case_source",
            ),
            # Supported means linked evidence and a named cause.
            models.CheckConstraint(
                condition=~Q(cause_status="supported")
                | (Q(evidence_document__isnull=False) & ~Q(cause="unknown")),
                name="reconciliation_case_supported",
            ),
            # The closure guard: RESOLVED only with a supported cause; otherwise closed
            # unexplained with a reason. Either closure gives every track a disposition.
            models.CheckConstraint(
                condition=~Q(status="resolved") | Q(cause_status="supported"),
                name="reconciliation_case_resolved",
            ),
            models.CheckConstraint(
                condition=~Q(status="closed_unexplained") | ~Q(closure_reason=""),
                name="reconciliation_case_unexplained",
            ),
            models.CheckConstraint(
                condition=Q(status__in=["open", "in_review"])
                | (
                    Q(closed_at__isnull=False)
                    & Q(closed_by__isnull=False)
                    & ~Q(bill_track="undecided")
                    & ~Q(cash_explanation="")
                ),
                name="reconciliation_case_closed",
            ),
            models.CheckConstraint(
                condition=~Q(bill_track="not_prepared") | ~Q(bill_note=""),
                name="reconciliation_case_bill_note",
            ),
            # One case per count difference on a first count (a period has one by its key).
            models.UniqueConstraint(
                fields=["count"], condition=Q(source="count"), name="reconciliation_case_count"
            ),
        ]
        indexes: ClassVar[list[Any]] = [
            models.Index(fields=["status", "opened_at"], name="reconciliation_case_open"),
            models.Index(fields=["owner", "status"], name="reconciliation_case_owner"),
        ]

    def __str__(self) -> str:
        return f"case {self.number}"


class CaseEvent(models.Model):
    """What happened on a case, append-only. ``notified`` records who was told, in the
    application only: nothing is sent anywhere."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    case = models.ForeignKey(DiscrepancyCase, on_delete=models.PROTECT, related_name="events")
    kind = models.CharField(max_length=20, choices=EVENT_KINDS)
    recipients = models.CharField(max_length=200, blank=True)
    note = models.CharField(max_length=200, blank=True)
    data = models.JSONField(default=dict)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    at = models.DateTimeField()

    class Meta:
        ordering: ClassVar[list[str]] = ["case", "at", "id"]
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(
                condition=~Q(kind="notified") | ~Q(recipients=""),
                name="reconciliation_event_recipients",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.kind} on {self.case_id}"


class CaseBillLink(models.Model):
    """A missing-medicine bill line linked to its case, for its quantity. A line belongs to one
    case; it is never part of a period's billed quantity."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    case = models.ForeignKey(DiscrepancyCase, on_delete=models.PROTECT, related_name="bill_links")
    bill_line = models.OneToOneField(BillLine, on_delete=models.PROTECT, related_name="+")
    linked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    linked_at = models.DateTimeField()

    def __str__(self) -> str:
        return f"{self.bill_line_id} on {self.case_id}"


class CaseCashLink(models.Model):
    """An actual cash record (a posted finance document) linked to a case's cash track. It
    explains nothing about who paid or why; the payer stays unknown unless evidenced."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    case = models.ForeignKey(DiscrepancyCase, on_delete=models.PROTECT, related_name="cash_links")
    document = models.ForeignKey(PostedDocument, on_delete=models.PROTECT, related_name="+")
    linked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    linked_at = models.DateTimeField()

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.UniqueConstraint(fields=["case", "document"], name="reconciliation_cash_once"),
        ]

    def __str__(self) -> str:
        return f"{self.document_id} on {self.case_id}"
