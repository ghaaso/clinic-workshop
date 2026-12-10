"""Inventory tables S01 owns: Batch and Location (data model, inventory rows).

Stock movements, balances, layers and receipts arrive with S02 and S03 in this app's later
migrations. A Batch here is an identity (item, lot, expiry with its precision, provenance); it
carries no quantity. A Location is a place stock can be held: one usable pharmacy location and
one virtual HOLD location initially, not multiple rooms or branches.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any, ClassVar

from django.db import models
from django.db.models import F, Q

from clinic.catalogue.models import Item
from clinic.shared.text import bounded_key

EXPIRY_PRECISIONS = [("day", "day"), ("month", "month"), ("unknown", "unknown")]
PROVENANCE = [
    ("verified", "verified"),
    ("unverified", "unverified"),
    ("quarantined", "quarantined"),
]
LOCATION_KINDS = [("usable", "usable"), ("hold", "hold")]


class Location(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    code = models.CharField(max_length=32)
    code_key = models.CharField(max_length=32, unique=True, editable=False)
    name = models.CharField(max_length=80)
    kind = models.CharField(max_length=8, choices=LOCATION_KINDS)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            # Initially one active usable location and one active hold location.
            models.UniqueConstraint(
                fields=["kind"],
                condition=Q(is_active=True),
                name="inventory_location_one_active_kind",
            ),
            models.CheckConstraint(condition=~Q(code=""), name="inventory_location_has_code"),
            models.CheckConstraint(
                condition=Q(kind__in=["usable", "hold"]), name="inventory_location_kind_valid"
            ),
        ]
        ordering: ClassVar[list[str]] = ["kind", "code_key"]

    def __str__(self) -> str:
        return f"{self.code} ({self.kind})"

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip()
        self.code_key = bounded_key(self.code, 32, "location code")
        super().save(*args, **kwargs)


class Batch(models.Model):
    """A supplier lot of one item with its printed expiry, at the precision it was printed."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    item = models.ForeignKey(Item, on_delete=models.PROTECT, related_name="batches")
    lot = models.CharField(max_length=64, blank=True)
    lot_key = models.CharField(max_length=64, blank=True, editable=False)
    # Month-only expiry is stored as the first day of that month with precision "month";
    # an unknown expiry is NULL with precision "unknown". No day is ever guessed.
    expiry_date = models.DateField(null=True, blank=True)
    expiry_precision = models.CharField(max_length=8, choices=EXPIRY_PRECISIONS)
    provenance_status = models.CharField(max_length=12, choices=PROVENANCE)
    conflict_note = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.UniqueConstraint(
                fields=["item", "lot_key", "expiry_date", "expiry_precision"],
                condition=~Q(lot_key=""),
                nulls_distinct=False,
                name="inventory_batch_identity_unique",
            ),
            models.CheckConstraint(
                condition=Q(expiry_precision__in=["day", "month", "unknown"]),
                name="inventory_batch_precision_valid",
            ),
            models.CheckConstraint(
                condition=Q(provenance_status__in=["verified", "unverified", "quarantined"]),
                name="inventory_batch_provenance_valid",
            ),
            models.CheckConstraint(
                condition=(Q(expiry_precision="unknown") & Q(expiry_date__isnull=True))
                | (~Q(expiry_precision="unknown") & Q(expiry_date__isnull=False)),
                name="inventory_batch_precision_matches_date",
            ),
            models.CheckConstraint(
                condition=~Q(expiry_precision="month") | Q(expiry_date__day=1),
                name="inventory_batch_month_is_first_day",
            ),
            # Held until verified: a batch with no lot or no expiry cannot be "verified".
            models.CheckConstraint(
                condition=Q(provenance_status__in=["unverified", "quarantined"])
                | (~Q(lot_key="") & Q(expiry_date__isnull=False)),
                name="inventory_batch_verified_needs_lot_and_expiry",
            ),
        ]
        indexes: ClassVar[list[Any]] = [
            models.Index(fields=["expiry_date"], name="inventory_batch_expiry"),
            models.Index(fields=["item", "lot_key"], name="inventory_batch_item_lot"),
        ]
        ordering: ClassVar[list[str]] = ["expiry_date", "lot_key", "id"]

    def __str__(self) -> str:
        return f"{self.lot or '(no lot)'} of {self.item_id}"

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.lot = self.lot.strip()
        self.lot_key = bounded_key(self.lot, 64, "lot")
        super().save(*args, **kwargs)


# --- S02: the stock ledger --------------------------------------------------------------------
# Movements, layers and allocations are immutable; balances, layer remainders and scope
# sequences are projections maintained in the same transaction by clinic.inventory.ledger and
# checked at commit by deferred database triggers (migration 0005). Only inventory writes them.


class StockScope(models.Model):
    """One item at one location: the unit of locking, the movement sequence and the count
    gate. The sequence is assigned while this row is locked, so it gives a committed order for
    count cutoffs (never MAX of a global sequence)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    item = models.ForeignKey(Item, on_delete=models.PROTECT, related_name="+")
    location = models.ForeignKey(Location, on_delete=models.PROTECT, related_name="+")
    last_sequence = models.BigIntegerField(default=0)
    # Set by a count (S05) while the scope is gated; postings then get COUNT_IN_PROGRESS.
    gate_reference = models.UUIDField(null=True, blank=True)
    gated_at = models.DateTimeField(null=True, blank=True)
    # Set when the projection verification finds a mismatch: the scope is read-only until a
    # controlled repair (data model, "StockBalance is a transactionally maintained projection").
    review_required_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.UniqueConstraint(fields=["item", "location"], name="inventory_scope_unique"),
            models.CheckConstraint(
                condition=Q(last_sequence__gte=0), name="inventory_scope_sequence_nonnegative"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.item_id} at {self.location_id}"


class StockBalance(models.Model):
    """On-hand quantity of one batch at one location (projection of its movements)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    scope = models.ForeignKey(StockScope, on_delete=models.PROTECT, related_name="balances")
    batch = models.ForeignKey(Batch, on_delete=models.PROTECT, related_name="+")
    location = models.ForeignKey(Location, on_delete=models.PROTECT, related_name="+")
    quantity = models.DecimalField(max_digits=20, decimal_places=6, default=Decimal(0))
    last_sequence = models.BigIntegerField(default=0)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.UniqueConstraint(fields=["batch", "location"], name="inventory_balance_unique"),
            models.CheckConstraint(
                condition=Q(quantity__gte=0), name="inventory_balance_nonnegative"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.quantity} of {self.batch_id} at {self.location_id}"


MOVEMENT_KINDS = [
    ("receipt", "receipt"),
    ("issue", "issue"),
    ("transfer_out", "transfer_out"),
    ("transfer_in", "transfer_in"),
    ("return", "return"),
    ("adjustment", "adjustment"),
    ("opening", "opening"),
    ("reversal", "reversal"),
]
MOVEMENT_KIND_NAMES = [name for name, _ in MOVEMENT_KINDS]


class StockMovement(models.Model):
    """One signed, immutable change of one batch at one location, in base units."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    document = models.ForeignKey(
        "clinic_operations.PostedDocument", on_delete=models.PROTECT, related_name="+"
    )
    line_no = models.PositiveIntegerField()
    effect = models.CharField(max_length=16, default="main")
    kind = models.CharField(max_length=16, choices=MOVEMENT_KINDS)
    scope = models.ForeignKey(StockScope, on_delete=models.PROTECT, related_name="+")
    sequence = models.BigIntegerField()
    item = models.ForeignKey(Item, on_delete=models.PROTECT, related_name="+")
    batch = models.ForeignKey(Batch, on_delete=models.PROTECT, related_name="+")
    location = models.ForeignKey(Location, on_delete=models.PROTECT, related_name="+")
    delta = models.DecimalField(max_digits=20, decimal_places=6)
    # What was entered, kept beside the base quantity (conversion snapshot).
    entered_quantity = models.DecimalField(max_digits=20, decimal_places=6, null=True, blank=True)
    conversion = models.ForeignKey(
        "clinic_catalogue.UnitConversion",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )
    reason = models.CharField(max_length=64, blank=True)
    reversal_of = models.OneToOneField(
        "self", on_delete=models.PROTECT, null=True, blank=True, related_name="reversed_by"
    )
    posted_at = models.DateTimeField()

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.UniqueConstraint(
                fields=["document", "line_no", "effect"], name="inventory_movement_source_unique"
            ),
            models.UniqueConstraint(
                fields=["scope", "sequence"], name="inventory_movement_sequence_unique"
            ),
            models.CheckConstraint(condition=~Q(delta=0), name="inventory_movement_nonzero"),
            models.CheckConstraint(
                condition=Q(kind__in=MOVEMENT_KIND_NAMES), name="inventory_movement_kind"
            ),
            models.CheckConstraint(
                condition=Q(sequence__gte=1), name="inventory_movement_sequence_positive"
            ),
            models.CheckConstraint(
                condition=(Q(kind="reversal") & Q(reversal_of__isnull=False))
                | (~Q(kind="reversal") & Q(reversal_of__isnull=True)),
                name="inventory_movement_reversal_link",
            ),
        ]
        indexes: ClassVar[list[Any]] = [
            models.Index(fields=["item", "location", "sequence"], name="inventory_movement_seq"),
            models.Index(fields=["batch", "location"], name="inventory_movement_batch"),
        ]
        ordering: ClassVar[list[str]] = ["scope", "sequence"]

    def __str__(self) -> str:
        return f"{self.delta} {self.kind} seq {self.sequence}"


class StockLayer(models.Model):
    """Quantity received (or brought in) at one time, with its cost and provenance.

    Consumed FIFO within a batch by allocations; ``remaining`` is the only column that changes,
    always equal to ``original`` minus its allocations (checked at commit). A transfer creates a
    child layer at the target that keeps the parent's cost and delivery date. Unknown cost is
    NULL, never zero.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    created_by = models.OneToOneField(
        StockMovement, on_delete=models.PROTECT, related_name="created_layer"
    )
    batch = models.ForeignKey(Batch, on_delete=models.PROTECT, related_name="+")
    location = models.ForeignKey(Location, on_delete=models.PROTECT, related_name="+")
    original = models.DecimalField(max_digits=20, decimal_places=6)
    remaining = models.DecimalField(max_digits=20, decimal_places=6)
    unit_cost = models.DecimalField(max_digits=20, decimal_places=6, null=True, blank=True)
    origin_date = models.DateField()
    origin_sequence = models.BigIntegerField()
    parent = models.ForeignKey(
        "self", on_delete=models.PROTECT, null=True, blank=True, related_name="children"
    )

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(condition=Q(original__gt=0), name="inventory_layer_positive"),
            models.CheckConstraint(
                condition=Q(remaining__gte=0) & Q(remaining__lte=F("original")),
                name="inventory_layer_remaining_range",
            ),
            models.CheckConstraint(
                condition=Q(unit_cost__isnull=True) | Q(unit_cost__gte=0),
                name="inventory_layer_cost_nonnegative",
            ),
        ]
        indexes: ClassVar[list[Any]] = [
            models.Index(
                fields=["batch", "location", "origin_sequence"], name="inventory_layer_fifo"
            ),
        ]

    def __str__(self) -> str:
        return f"layer {self.remaining}/{self.original}"


class LayerAllocation(models.Model):
    """Quantity a movement took from (positive) or gave back to (negative, a reversal) a
    layer. Immutable; a reversal adds the opposite row linked by ``reversal_of``."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    movement = models.ForeignKey(StockMovement, on_delete=models.PROTECT, related_name="+")
    layer = models.ForeignKey(StockLayer, on_delete=models.PROTECT, related_name="+")
    quantity = models.DecimalField(max_digits=20, decimal_places=6)
    reversal_of = models.OneToOneField(
        "self", on_delete=models.PROTECT, null=True, blank=True, related_name="reversed_by"
    )

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(
                condition=(Q(quantity__gt=0) & Q(reversal_of__isnull=True))
                | (Q(quantity__lt=0) & Q(reversal_of__isnull=False)),
                name="inventory_allocation_sign",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.quantity} from {self.layer_id}"
