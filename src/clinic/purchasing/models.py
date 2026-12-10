"""Purchasing tables S03 owns: suppliers, return-policy versions, purchase orders and their lines.

Nothing in this module changes stock or money. An order records what was requested, who
approved it (verbal approval captured as evidence, Q-03), what was ordered and how each line
ended (Q-17). Received quantities are never stored on an order line: they are read from posted
receipts that are not reversed (``clinic.purchasing.orders.received_by_line``), so a reversal
through History cannot leave an order line claiming goods that are no longer owned.

A supplier's usual order and delivery days are free text for information only, never timers
(notebook amendment, R-77). A supplier has no return policy until a policy version is recorded:
"unknown" is the default and no universal return period exists (Q-07).
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any, ClassVar

from django.conf import settings
from django.db import models
from django.db.models import F, Q

from clinic.catalogue.models import Item, UnitConversion
from clinic.operations.models import DraftDocument
from clinic.shared.text import bounded_key


def reference_key(text: str) -> str:
    """A supplier reference compared without case, spacing or punctuation, so "DN-001",
    "dn 001" and "DN001" are one reference (S03 gate G03-09). Empty if it has no letter or digit."""
    return "".join(ch for ch in bounded_key(text, 64, "reference") if ch.isalnum())


class PurchasingCounter(models.Model):
    """Human numbers for unposted purchasing records (orders, delivery checks). Gaps are
    allowed and a number is never reused; posted receipts take the kernel's own numbers."""

    prefix = models.CharField(max_length=8, primary_key=True)
    last_value = models.BigIntegerField(default=0)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(
                condition=Q(last_value__gte=0), name="purchasing_counter_nonnegative"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.prefix} {self.last_value}"


class Supplier(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=120)
    name_key = models.CharField(max_length=120, unique=True, editable=False)
    contact = models.CharField(max_length=160, blank=True)
    # Information only (notebook amendment): never a timer, reminder or expected delivery.
    usual_order_days = models.CharField(max_length=120, blank=True)
    usual_delivery_days = models.CharField(max_length=120, blank=True)
    order_channel = models.CharField(max_length=120, blank=True)
    is_active = models.BooleanField(default=True)
    version = models.PositiveIntegerField(default=1)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    created_at = models.DateTimeField()
    updated_at = models.DateTimeField()

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(condition=~Q(name=""), name="purchasing_supplier_has_name"),
        ]
        ordering: ClassVar[list[str]] = ["name_key", "id"]

    def __str__(self) -> str:
        return self.name

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.name = " ".join(self.name.split())
        self.name_key = bounded_key(self.name, 120, "supplier name")
        super().save(*args, **kwargs)


POLICY_STATES = [("unknown", "unknown"), ("confirmed", "confirmed")]


class ReturnPolicyVersion(models.Model):
    """One recorded version of a supplier's return policy. A confirmed policy counts its
    duration from the actual delivery date (PDF p.41: within three months after delivery, as
    REPORTED for one supplier; never applied to another supplier by default)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    supplier = models.ForeignKey(Supplier, on_delete=models.PROTECT, related_name="policies")
    version = models.PositiveIntegerField()
    status = models.CharField(max_length=10, choices=POLICY_STATES)
    duration_days = models.PositiveIntegerField(null=True, blank=True)
    eligible_items = models.CharField(max_length=300, blank=True)
    evidence = models.CharField(max_length=300, blank=True)
    effective_from = models.DateField()
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    recorded_at = models.DateTimeField()

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.UniqueConstraint(
                fields=["supplier", "version"], name="purchasing_policy_version_unique"
            ),
            models.CheckConstraint(
                condition=Q(status__in=["unknown", "confirmed"]), name="purchasing_policy_status"
            ),
            models.CheckConstraint(
                condition=(Q(status="confirmed") & Q(duration_days__gt=0) & ~Q(evidence=""))
                | (Q(status="unknown") & Q(duration_days__isnull=True)),
                name="purchasing_policy_confirmed_needs_duration_and_evidence",
            ),
        ]
        ordering: ClassVar[list[str]] = ["supplier", "-version"]

    def __str__(self) -> str:
        return f"{self.supplier_id} policy v{self.version} ({self.status})"


ORDER_STATES = [
    ("draft", "draft"),
    ("approval_requested", "approval_requested"),
    ("approved", "approved"),
    ("ordered", "ordered"),
    ("cancelled", "cancelled"),
]
ORDER_STATE_NAMES = [name for name, _ in ORDER_STATES]
APPROVAL_METHODS = [
    ("verbal_in_person", "verbal_in_person"),
    ("verbal_phone", "verbal_phone"),
    ("written_message", "written_message"),
]
APPROVAL_METHOD_NAMES = [name for name, _ in APPROVAL_METHODS]


class PurchaseOrder(models.Model):
    """A purchase request that becomes an order: draft -> approval requested -> approved ->
    ordered, or cancelled. "Partly received" and "completed" are read from posted receipts,
    never stored. An unanswered approval request stays open; it is not a rejection (Q-17)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    number = models.CharField(max_length=16, unique=True)
    supplier = models.ForeignKey(Supplier, on_delete=models.PROTECT, related_name="orders")
    status = models.CharField(max_length=20, choices=ORDER_STATES, default="draft")
    version = models.PositiveIntegerField(default=1)
    note = models.CharField(max_length=300, blank=True)
    needed_by = models.DateField(null=True, blank=True)
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    requested_at = models.DateTimeField()
    updated_at = models.DateTimeField()
    approval_requested_at = models.DateTimeField(null=True, blank=True)
    # Verbal approval as evidence (native digital approval is a proposed future behaviour): who
    # gave it, how and when, and who recorded it. REPORTED by the recorder, not a signature.
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    approval_method = models.CharField(max_length=20, choices=APPROVAL_METHODS, blank=True)
    approval_given_at = models.DateTimeField(null=True, blank=True)
    approval_note = models.CharField(max_length=300, blank=True)
    approval_recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    approval_recorded_at = models.DateTimeField(null=True, blank=True)
    ordered_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    ordered_at = models.DateTimeField(null=True, blank=True)
    order_reference = models.CharField(max_length=120, blank=True)
    cancel_reason = models.CharField(max_length=300, blank=True)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(
                condition=Q(status__in=ORDER_STATE_NAMES), name="purchasing_order_status"
            ),
            models.CheckConstraint(
                condition=Q(approval_method="") | Q(approval_method__in=APPROVAL_METHOD_NAMES),
                name="purchasing_order_approval_method",
            ),
            # Approved and ordered orders carry the approval evidence in full.
            models.CheckConstraint(
                condition=~Q(status__in=["approved", "ordered"])
                | (
                    Q(approved_by__isnull=False)
                    & ~Q(approval_method="")
                    & Q(approval_given_at__isnull=False)
                    & Q(approval_recorded_by__isnull=False)
                    & Q(approval_recorded_at__isnull=False)
                ),
                name="purchasing_order_approval_evidence",
            ),
            models.CheckConstraint(
                condition=~Q(status="ordered")
                | (Q(ordered_by__isnull=False) & Q(ordered_at__isnull=False)),
                name="purchasing_order_ordered_fields",
            ),
            models.CheckConstraint(
                condition=~Q(status="cancelled") | ~Q(cancel_reason=""),
                name="purchasing_order_cancel_reason",
            ),
        ]
        indexes: ClassVar[list[Any]] = [
            models.Index(fields=["supplier", "status"], name="purchasing_order_supplier"),
        ]
        ordering: ClassVar[list[str]] = ["-requested_at", "number"]

    def __str__(self) -> str:
        return self.number


DISPOSITIONS = [
    ("open", "open"),
    ("not_supplied", "not_supplied"),
    ("carried_forward", "carried_forward"),
    ("cancelled", "cancelled"),
]
DISPOSITION_NAMES = [name for name, _ in DISPOSITIONS]


class PurchaseOrderLine(models.Model):
    """One requested item in exact base units, with the entered pack kept beside it.

    Open quantity = ordered - received (posted, unreversed receipts) - cancelled - carried.
    "Not supplied" keeps the line open; carrying forward moves the open quantity to a line on
    another order (``carried_from``, times requested + 1); cancelling closes it. A new line
    for an item that has an open line elsewhere is a warning, never an error (Q-17)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    order = models.ForeignKey(PurchaseOrder, on_delete=models.PROTECT, related_name="lines")
    line_no = models.PositiveIntegerField()
    item = models.ForeignKey(Item, on_delete=models.PROTECT, related_name="+")
    conversion = models.ForeignKey(
        UnitConversion, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    unit_label = models.CharField(max_length=32)
    entered_quantity = models.DecimalField(max_digits=20, decimal_places=6)
    ordered_base = models.DecimalField(max_digits=20, decimal_places=6)
    cancelled_base = models.DecimalField(max_digits=20, decimal_places=6, default=Decimal(0))
    carried_base = models.DecimalField(max_digits=20, decimal_places=6, default=Decimal(0))
    disposition = models.CharField(max_length=16, choices=DISPOSITIONS, default="open")
    times_requested = models.PositiveIntegerField(default=1)
    carried_from = models.OneToOneField(
        "self", on_delete=models.PROTECT, null=True, blank=True, related_name="carried_to"
    )
    supplier_note = models.CharField(max_length=300, blank=True)
    disposition_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    disposition_at = models.DateTimeField(null=True, blank=True)
    version = models.PositiveIntegerField(default=1)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.UniqueConstraint(fields=["order", "line_no"], name="purchasing_line_unique"),
            models.CheckConstraint(
                condition=Q(ordered_base__gt=0) & Q(entered_quantity__gt=0),
                name="purchasing_line_positive",
            ),
            models.CheckConstraint(
                condition=Q(cancelled_base__gte=0)
                & Q(carried_base__gte=0)
                & Q(ordered_base__gte=F("cancelled_base") + F("carried_base")),
                name="purchasing_line_closed_within_ordered",
            ),
            models.CheckConstraint(
                condition=Q(disposition__in=DISPOSITION_NAMES), name="purchasing_line_disposition"
            ),
            models.CheckConstraint(
                condition=Q(times_requested__gte=1), name="purchasing_line_times_requested"
            ),
            models.CheckConstraint(
                condition=~Q(disposition="carried_forward") | Q(carried_base__gt=0),
                name="purchasing_line_carried_has_quantity",
            ),
            models.CheckConstraint(
                condition=~Q(disposition="cancelled") | Q(cancelled_base__gt=0),
                name="purchasing_line_cancelled_has_quantity",
            ),
        ]
        indexes: ClassVar[list[Any]] = [
            models.Index(fields=["item", "disposition"], name="purchasing_line_item"),
        ]
        ordering: ClassVar[list[str]] = ["order", "line_no"]

    def __str__(self) -> str:
        return f"{self.order_id} line {self.line_no}"


class OrderEvent(models.Model):
    """Append-only history of an order and its lines: who changed what, when and why. The
    line is named by number, so a line removed from a draft keeps its history."""

    id = models.BigAutoField(primary_key=True)
    order = models.ForeignKey(PurchaseOrder, on_delete=models.PROTECT, related_name="events")
    line_no = models.PositiveIntegerField(null=True, blank=True)
    action = models.CharField(max_length=40)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    at = models.DateTimeField()
    detail = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering: ClassVar[list[str]] = ["id"]
        indexes: ClassVar[list[Any]] = [
            models.Index(fields=["order", "id"], name="purchasing_event_order"),
        ]

    def __str__(self) -> str:
        return f"{self.action} on {self.order_id}"


# --- delivery checks (two-step receiving, T22) -------------------------------------------------

REJECTION_REASONS = [
    ("damaged_on_arrival", "damaged_on_arrival"),
    ("expired_or_short_dated", "expired_or_short_dated"),
    ("wrong_item_or_strength", "wrong_item_or_strength"),
    ("not_ordered", "not_ordered"),
    ("other", "other"),
]
REJECTION_REASON_NAMES = [name for name, _ in REJECTION_REASONS]
CUSTODY = [
    ("held_at_clinic", "held_at_clinic"),
    ("returned_with_delivery", "returned_with_delivery"),
    ("unknown", "unknown"),
]
CUSTODY_NAMES = [name for name, _ in CUSTODY]
EXPIRY_PRECISIONS = ["day", "month", "unknown"]


class DeliveryCheck(DraftDocument):
    """What the receiver checked when a delivery arrived: a draft with no stock or money effect.

    Saved and resumed by the receiver step by step; "Save delivery check" sets ``submitted_at``
    and it then awaits verification. A verifier other than the receiver verifies and posts it
    (``receipt.verify``; PROPOSED Q-18 answer): only then does accepted quantity become owned
    stock. A payment noted here is a payment draft that nothing posts (Q-18). The invoice may be
    pending: no reference and no file yet.
    """

    number = models.CharField(max_length=16, unique=True)
    supplier = models.ForeignKey(Supplier, on_delete=models.PROTECT, related_name="deliveries")
    purchase_order = models.ForeignKey(
        PurchaseOrder, on_delete=models.PROTECT, null=True, blank=True, related_name="deliveries"
    )
    delivery_date = models.DateField()
    delivery_reference = models.CharField(max_length=64)
    delivery_reference_key = models.CharField(max_length=64, editable=False)
    invoice_reference = models.CharField(max_length=64, blank=True)
    invoice_attachment = models.ForeignKey(
        "clinic_documents.Attachment",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )
    payment_noted_minor = models.BigIntegerField(null=True, blank=True)
    payment_currency = models.CharField(max_length=3, blank=True)
    payment_note = models.CharField(max_length=200, blank=True)
    submitted_at = models.DateTimeField(null=True, blank=True)
    verified_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    verified_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            # The same supplier delivery is received once: a second check with the same
            # reference is refused unless the first was abandoned.
            models.UniqueConstraint(
                fields=["supplier", "delivery_reference_key"],
                condition=~Q(status="abandoned"),
                name="purchasing_delivery_once",
            ),
            models.CheckConstraint(
                condition=~Q(delivery_reference_key=""), name="purchasing_delivery_has_reference"
            ),
            models.CheckConstraint(
                condition=Q(status__in=["draft", "posted", "abandoned"]),
                name="purchasing_delivery_status",
            ),
            models.CheckConstraint(
                condition=(Q(status="posted") & Q(posted_document__isnull=False))
                | (~Q(status="posted") & Q(posted_document__isnull=True)),
                name="purchasing_delivery_posted_link",
            ),
            models.CheckConstraint(
                condition=~Q(status="posted")
                | (
                    Q(submitted_at__isnull=False)
                    & Q(verified_by__isnull=False)
                    & Q(verified_at__isnull=False)
                ),
                name="purchasing_delivery_posted_is_verified",
            ),
            # Maker and verifier are different people (no self-approval exception is named).
            models.CheckConstraint(
                condition=Q(verified_by__isnull=True) | ~Q(verified_by=F("created_by")),
                name="purchasing_delivery_verifier_not_receiver",
            ),
            models.CheckConstraint(
                condition=(
                    Q(payment_noted_minor__isnull=True)
                    & Q(payment_currency="")
                    & Q(payment_note="")
                )
                | (Q(payment_noted_minor__gt=0) & ~Q(payment_currency="")),
                name="purchasing_delivery_payment_draft",
            ),
        ]
        indexes: ClassVar[list[Any]] = [
            models.Index(fields=["status", "submitted_at"], name="purchasing_delivery_waiting"),
            models.Index(fields=["supplier", "delivery_date"], name="purchasing_delivery_date"),
        ]
        ordering: ClassVar[list[str]] = ["-created_at", "number"]

    def __str__(self) -> str:
        return self.number

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.delivery_reference = " ".join(self.delivery_reference.split())
        self.delivery_reference_key = reference_key(self.delivery_reference)
        update_fields = kwargs.get("update_fields")
        if update_fields is not None and "delivery_reference" in update_fields:
            kwargs["update_fields"] = [*update_fields, "delivery_reference_key"]
        super().save(*args, **kwargs)


class DeliveryCheckLine(models.Model):
    """One item of a delivery: offered = accepted + rejected, in the entered pack and in exact
    base units (converted by the server from the pack version, which is kept beside it).

    Quantities are empty until the receiver enters them (step 2); batch and expiry follow
    (step 3). Rejected quantity is a record of goods not taken into owned stock, with what
    happened to them physically (custody); it never becomes stock or a payable.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    check_document = models.ForeignKey(
        DeliveryCheck, on_delete=models.PROTECT, related_name="lines"
    )
    line_no = models.PositiveIntegerField()
    item = models.ForeignKey(Item, on_delete=models.PROTECT, related_name="+")
    conversion = models.ForeignKey(
        UnitConversion, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    unit_label = models.CharField(max_length=32)
    ratio_numerator = models.PositiveIntegerField(default=1)
    ratio_denominator = models.PositiveIntegerField(default=1)
    order_line = models.ForeignKey(
        PurchaseOrderLine, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    offered = models.DecimalField(max_digits=20, decimal_places=6, null=True, blank=True)
    accepted = models.DecimalField(max_digits=20, decimal_places=6, null=True, blank=True)
    rejected = models.DecimalField(max_digits=20, decimal_places=6, null=True, blank=True)
    offered_base = models.DecimalField(max_digits=20, decimal_places=6, null=True, blank=True)
    accepted_base = models.DecimalField(max_digits=20, decimal_places=6, null=True, blank=True)
    rejected_base = models.DecimalField(max_digits=20, decimal_places=6, null=True, blank=True)
    rejected_reason = models.CharField(max_length=24, choices=REJECTION_REASONS, blank=True)
    rejected_note = models.CharField(max_length=200, blank=True)
    rejected_custody = models.CharField(max_length=24, choices=CUSTODY, blank=True)
    lot = models.CharField(max_length=64, blank=True)
    expiry_date = models.DateField(null=True, blank=True)
    expiry_precision = models.CharField(max_length=8, blank=True)
    batch_entered = models.BooleanField(default=False)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.UniqueConstraint(
                fields=["check_document", "line_no"], name="purchasing_delivery_line_unique"
            ),
            # Quantities are entered together; once entered, accepted + rejected = offered.
            models.CheckConstraint(
                condition=(
                    Q(offered__isnull=True)
                    & Q(accepted__isnull=True)
                    & Q(rejected__isnull=True)
                    & Q(offered_base__isnull=True)
                    & Q(accepted_base__isnull=True)
                    & Q(rejected_base__isnull=True)
                )
                | (
                    Q(offered__gt=0)
                    & Q(accepted__gte=0)
                    & Q(rejected__gte=0)
                    & Q(offered=F("accepted") + F("rejected"))
                    & Q(offered_base__gt=0)
                    & Q(accepted_base__gte=0)
                    & Q(rejected_base__gte=0)
                    & Q(offered_base=F("accepted_base") + F("rejected_base"))
                ),
                name="purchasing_delivery_line_split",
            ),
            models.CheckConstraint(
                condition=Q(rejected__isnull=True)
                | Q(rejected=0)
                | Q(rejected_reason__in=REJECTION_REASON_NAMES),
                name="purchasing_delivery_line_rejection_reason",
            ),
            models.CheckConstraint(
                condition=Q(rejected_reason="") | Q(rejected_reason__in=REJECTION_REASON_NAMES),
                name="purchasing_delivery_line_reason_valid",
            ),
            models.CheckConstraint(
                condition=Q(rejected_custody="") | Q(rejected_custody__in=CUSTODY_NAMES),
                name="purchasing_delivery_line_custody_valid",
            ),
            # A line whose batch step is done says where any rejected goods are.
            models.CheckConstraint(
                condition=Q(batch_entered=False)
                | Q(rejected__isnull=True)
                | Q(rejected=0)
                | ~Q(rejected_custody=""),
                name="purchasing_delivery_line_rejected_custody",
            ),
            models.CheckConstraint(
                condition=Q(expiry_precision="") | Q(expiry_precision__in=EXPIRY_PRECISIONS),
                name="purchasing_delivery_line_precision_valid",
            ),
            models.CheckConstraint(
                condition=(Q(expiry_precision__in=["", "unknown"]) & Q(expiry_date__isnull=True))
                | (Q(expiry_precision__in=["day", "month"]) & Q(expiry_date__isnull=False)),
                name="purchasing_delivery_line_precision_matches_date",
            ),
            models.CheckConstraint(
                condition=~Q(expiry_precision="month") | Q(expiry_date__day=1),
                name="purchasing_delivery_line_month_first_day",
            ),
        ]
        ordering: ClassVar[list[str]] = ["check_document", "line_no"]

    def __str__(self) -> str:
        return f"{self.check_document_id} line {self.line_no}"


# --- S06: physical returns to a supplier (S06 decision record, D06-12 onwards) ---------------
#
# A return is a stock document only: return movements out of named receipt layers. It never
# recognizes a credit, a refund or a replacement and never changes a payable; those are linked
# to its lines when the supplier settles (finance.ReturnSettlementLink). The return period is
# the supplier's recorded policy in force on the delivery date; without a confirmed one the
# line says "policy unknown" (the REPORTED "expired items within three months after delivery",
# coverage unknown, stays a notice, never a default).

RETURN_REASONS = [
    ("expired", "expired or near expiry"),
    ("damaged", "damaged after acceptance"),
    ("wrong_item", "wrong item, strength or form"),
    ("other", "other stated reason"),
]


class SupplierReturn(models.Model):
    """Goods dispatched back to one supplier under one posted return document (UI-12)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    document = models.OneToOneField(
        "clinic_operations.PostedDocument", on_delete=models.PROTECT, related_name="+"
    )
    supplier = models.ForeignKey(Supplier, on_delete=models.PROTECT, related_name="+")
    dispatch_date = models.DateField()
    reference = models.CharField(max_length=64)
    reason = models.CharField(max_length=12, choices=RETURN_REASONS)
    note = models.CharField(max_length=300, blank=True)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(
                condition=Q(reason__in=[k for k, _ in RETURN_REASONS]),
                name="purchasing_return_reason",
            ),
            models.CheckConstraint(condition=~Q(reference=""), name="purchasing_return_reference"),
        ]

    def __str__(self) -> str:
        return f"return {self.reference}"


class SupplierReturnLine(models.Model):
    """One quantity sent back out of one receipt layer, with the return period as it stood:
    the confirmed policy in force on the delivery date and its deadline, or unknown. A line
    outside a confirmed period, or with the policy unknown, carries the evidence that the
    supplier takes it back (an override, never a default)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    supplier_return = models.ForeignKey(
        SupplierReturn, on_delete=models.PROTECT, related_name="lines"
    )
    line_no = models.PositiveIntegerField()
    movement = models.OneToOneField(
        "clinic_inventory.StockMovement", on_delete=models.PROTECT, related_name="+"
    )
    layer = models.ForeignKey(
        "clinic_inventory.StockLayer", on_delete=models.PROTECT, related_name="+"
    )
    receipt_line = models.ForeignKey(DeliveryCheckLine, on_delete=models.PROTECT, related_name="+")
    quantity = models.DecimalField(max_digits=20, decimal_places=6)
    delivery_date = models.DateField()
    policy = models.ForeignKey(
        ReturnPolicyVersion, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    deadline = models.DateField(null=True, blank=True)
    within_period = models.BooleanField(null=True, blank=True)
    evidence = models.CharField(max_length=300, blank=True)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.UniqueConstraint(
                fields=["supplier_return", "line_no"], name="purchasing_return_line_unique"
            ),
            models.CheckConstraint(
                condition=Q(quantity__gt=0), name="purchasing_return_line_positive"
            ),
            models.CheckConstraint(
                condition=(
                    Q(policy__isnull=False)
                    & Q(deadline__isnull=False)
                    & Q(within_period__isnull=False)
                )
                | (
                    Q(policy__isnull=True)
                    & Q(deadline__isnull=True)
                    & Q(within_period__isnull=True)
                ),
                name="purchasing_return_line_policy_shape",
            ),
            models.CheckConstraint(
                condition=(Q(within_period__isnull=False) & Q(within_period=True))
                | ~Q(evidence=""),
                name="purchasing_return_line_evidence",
            ),
        ]

    def __str__(self) -> str:
        return f"return line {self.line_no}"
