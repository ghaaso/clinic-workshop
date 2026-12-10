"""Staged imports, typed openings, the source ledger and the cutover (S10).

Data model, "Imports, audit and durability" and "Opening entries" (PROPOSED), as built:

- ``SourceFile``: the original bytes of one staged file with its SHA-256, kept unchanged (a
  trigger refuses every UPDATE and DELETE). The documents module accepts only PDF, JPEG and PNG
  for supplier invoices, so S10 keeps CSV originals here (D10-03, a proposal to move them).
- ``ColumnMapping``: one source's explicit column mapping at one version (append-only). The
  registers have no known schema (S10 scope), so a mapping is written from an authorized,
  minimized synthetic sample and never changes; a changed mapping is a new version.
- ``StagedBatch`` extends S02's ``ImportBatch`` (multi-table inheritance, additive: the
  operations tables keep the file hash, mapping version and draft state) with the target, the
  cutoff, the stage and the approval. ``StagedRow`` extends ``ImportRow`` (row number, source
  key, raw data, validation result) with the mapped values, the row state and its decision.
- ``SourceIdentity``: the source-to-new-id map. One row per posted source row, unique by source
  code and source id, so a row repeated in another file has no second effect (T14).
- ``StockOpening``, ``CashOpening``, ``PayOpening``: what each typed opening document posted.
  Supplier openings are S06's ``SupplierOpening`` documents, linked from their rows.
- ``Cutover``: from its date this application holds the one authoritative record of an item
  group (notebook amendment: no dual records, R-70).

Nothing here posts; every effect is written by a command in ``openings`` through the kernel.
"""

from __future__ import annotations

import uuid
from typing import Any, ClassVar

from django.conf import settings
from django.db import models
from django.db.models import Q

from clinic.operations.models import ImportBatch, ImportRow, PostedDocument

TARGETS = [
    ("stock", "opening stock (count sheet)"),
    ("supplier", "supplier opening balances"),
    ("cash", "opening cash per account"),
    ("pay", "already-accrued unpaid pay"),
    ("history", "register history (source-only)"),
]
TARGET_NAMES = [name for name, _ in TARGETS]
STAGES = [
    ("staged", "staged"),
    ("validated", "validated"),
    ("submitted", "submitted for approval"),
    ("approved", "approved"),
]
ROW_STATES = [
    ("pending", "not validated"),
    ("valid", "valid"),
    ("rejected", "rejected"),
    ("unresolved", "unresolved"),
    ("duplicate", "already imported"),
    ("excluded", "excluded"),
    ("source_only", "source-only"),
]
ROW_STATE_NAMES = [name for name, _ in ROW_STATES]
BASES = [("aggregate", "aggregate balance"), ("detailed", "one open item")]
GROUPS = [
    ("stock", "stock"),
    ("supplier", "supplier balances"),
    ("cash", "cash"),
    ("pay", "pay"),
]


class SourceFile(models.Model):
    """The original bytes of one staged file (append-only)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=120)
    sha256 = models.CharField(max_length=64)
    size_bytes = models.PositiveIntegerField()
    content = models.BinaryField()
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    uploaded_at = models.DateTimeField()

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(
                condition=Q(sha256__regex=r"^[0-9a-f]{64}$"), name="imports_sourcefile_sha256"
            ),
            models.CheckConstraint(condition=Q(size_bytes__gt=0), name="imports_sourcefile_size"),
        ]

    def __str__(self) -> str:
        return f"{self.name} ({self.sha256[:12]})"


class ColumnMapping(models.Model):
    """How one source's columns map to one target's fields, at one version (append-only)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    source_code = models.CharField(max_length=24)
    version = models.PositiveIntegerField()
    target = models.CharField(max_length=12, choices=TARGETS)
    # {target field: source column header}; unmapped optional fields are absent.
    columns = models.JSONField()
    date_format = models.CharField(max_length=16)
    source_form = models.CharField(max_length=200)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    created_at = models.DateTimeField()

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.UniqueConstraint(
                fields=["source_code", "version"], name="imports_mapping_version_once"
            ),
            # D10-05, D11-18: the SYN- prefix is required by a trigger (migration 0009) unless
            # the owner has authorized real opening files; the shape is required always.
            models.CheckConstraint(
                condition=Q(source_code__regex=r"^[A-Z0-9][A-Z0-9-]{0,23}$"),
                name="imports_mapping_source_shape",
            ),
            models.CheckConstraint(condition=Q(version__gte=1), name="imports_mapping_version"),
            models.CheckConstraint(
                condition=Q(target__in=TARGET_NAMES), name="imports_mapping_target"
            ),
        ]
        ordering: ClassVar[list[str]] = ["source_code", "-version"]

    def __str__(self) -> str:
        return self.label

    @property
    def label(self) -> str:
        return f"{self.source_code} v{self.version}"


class StagedBatch(ImportBatch):
    """One staged file for one target with its cutoff, stage and approval."""

    target = models.CharField(max_length=12, choices=TARGETS)
    mapping = models.ForeignKey(ColumnMapping, on_delete=models.PROTECT, related_name="batches")
    source_file = models.ForeignKey(SourceFile, on_delete=models.PROTECT, related_name="+")
    cutoff_date = models.DateField()
    stage = models.CharField(max_length=10, choices=STAGES, default="staged")
    validated_at = models.DateTimeField(null=True, blank=True)
    submitted_at = models.DateTimeField(null=True, blank=True)
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    approval_document = models.OneToOneField(
        PostedDocument, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    # The reconciliation sheet signed at approval: the control sheet as entered, the dry-run
    # totals and their differences (all zero, or the approval is refused).
    sheet = models.JSONField(default=dict, blank=True)
    # Set when the file is staged and never changed: a cash file naming a salary-paying account
    # is read only by cash.full holders from the start, raw rows included (D07-11, D10-24).
    restricted_rows = models.BooleanField(default=False)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(
                condition=Q(target__in=TARGET_NAMES), name="imports_batch_target"
            ),
            models.CheckConstraint(
                condition=Q(stage__in=["staged", "validated", "submitted", "approved"]),
                name="imports_batch_stage",
            ),
            models.CheckConstraint(
                condition=(
                    Q(stage="approved")
                    & Q(approved_by__isnull=False)
                    & Q(approval_document__isnull=False)
                )
                | (
                    ~Q(stage="approved")
                    & Q(approved_by__isnull=True)
                    & Q(approval_document__isnull=True)
                ),
                name="imports_batch_approval_recorded",
            ),
        ]
        ordering: ClassVar[list[str]] = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.target} {self.source_name}"


class StagedRow(ImportRow):
    """One source row: its identity, mapped values, state and the decision on it."""

    row_sha256 = models.CharField(max_length=64)
    source_id = models.CharField(max_length=96)
    state = models.CharField(max_length=12, choices=ROW_STATES, default="pending")
    mapped = models.JSONField(default=dict, blank=True)
    # A preparer's explicit decision: {"item": uuid} for an ambiguous medicine name, or an
    # exclusion with its reason. A rejected row is never turned valid by a decision.
    decision = models.JSONField(default=dict, blank=True)
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )
    decided_at = models.DateTimeField(null=True, blank=True)
    # A supplier row's S06 opening draft, entered by the preparer when the batch is submitted.
    supplier_opening = models.OneToOneField(
        "clinic_finance.SupplierOpening",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(
                condition=Q(state__in=ROW_STATE_NAMES), name="imports_row_state"
            ),
            models.CheckConstraint(
                condition=Q(row_sha256__regex=r"^[0-9a-f]{64}$"), name="imports_row_sha256"
            ),
            models.CheckConstraint(condition=~Q(source_id=""), name="imports_row_source_id"),
        ]
        ordering: ClassVar[list[str]] = ["row_number"]

    def __str__(self) -> str:
        return f"row {self.row_number} ({self.state})"


class SourceIdentity(models.Model):
    """The source-to-new-id map: one posted source row and what it became (append-only)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    source_code = models.CharField(max_length=24)
    source_id = models.CharField(max_length=96)
    file_sha256 = models.CharField(max_length=64)
    row_number = models.PositiveIntegerField()
    row = models.OneToOneField(StagedRow, on_delete=models.PROTECT, related_name="identity")
    batch = models.ForeignKey(StagedBatch, on_delete=models.PROTECT, related_name="identities")
    document = models.ForeignKey(PostedDocument, on_delete=models.PROTECT, related_name="+")
    target_kind = models.CharField(max_length=40)
    target_id = models.UUIDField()
    target_label = models.CharField(max_length=160)
    created_at = models.DateTimeField()

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.UniqueConstraint(
                fields=["source_code", "source_id"], name="imports_source_row_once"
            ),
            models.UniqueConstraint(
                fields=["file_sha256", "row_number"], name="imports_file_row_once"
            ),
        ]
        ordering: ClassVar[list[str]] = ["source_code", "row_number"]

    def __str__(self) -> str:
        return f"{self.source_code}:{self.source_id} -> {self.target_label}"


class StockOpening(models.Model):
    """Opening stock of one medicine: its opening layers and the opening count (S05) that
    opens its first period."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    item = models.OneToOneField("clinic_catalogue.Item", on_delete=models.PROTECT, related_name="+")
    batch = models.ForeignKey(StagedBatch, on_delete=models.PROTECT, related_name="+")
    document = models.OneToOneField(PostedDocument, on_delete=models.PROTECT, related_name="+")
    count = models.OneToOneField(
        "clinic_reconciliation.Count", on_delete=models.PROTECT, related_name="+"
    )
    cutoff_date = models.DateField()
    lines = models.PositiveIntegerField()
    unknown_cost_lines = models.PositiveIntegerField()

    def __str__(self) -> str:
        return f"opening stock {self.document_id}"


class CashOpening(models.Model):
    """Opening cash of one cash account at a cutoff (cash debit, opening control credit)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    cash_account = models.OneToOneField(
        "clinic_finance.CashAccount", on_delete=models.PROTECT, related_name="+"
    )
    batch = models.ForeignKey(StagedBatch, on_delete=models.PROTECT, related_name="+")
    document = models.OneToOneField(PostedDocument, on_delete=models.PROTECT, related_name="+")
    cutoff_date = models.DateField()
    amount_minor = models.BigIntegerField()
    currency_code = models.CharField(max_length=3)
    evidence = models.CharField(max_length=300)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(
                condition=Q(amount_minor__gt=0), name="imports_cashopening_positive"
            ),
        ]

    def __str__(self) -> str:
        return f"opening cash {self.document_id}"


class PayOpening(models.Model):
    """Already-accrued unpaid pay of one staff record at a cutoff: opening control debit and
    payroll payable credit, never payroll expense (T11). Restricted like pay."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    employee = models.ForeignKey(
        "clinic_people.Employee", on_delete=models.PROTECT, related_name="+"
    )
    basis = models.CharField(max_length=10, choices=BASES)
    reference = models.CharField(max_length=64, blank=True)
    reference_key = models.CharField(max_length=64, blank=True)
    batch = models.ForeignKey(StagedBatch, on_delete=models.PROTECT, related_name="+")
    document = models.OneToOneField(PostedDocument, on_delete=models.PROTECT, related_name="+")
    obligation = models.OneToOneField(
        "clinic_finance.Obligation", on_delete=models.PROTECT, related_name="+"
    )
    cutoff_date = models.DateField()
    due_date = models.DateField(null=True, blank=True)
    amount_minor = models.BigIntegerField()
    currency_code = models.CharField(max_length=3)
    evidence = models.CharField(max_length=300)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(
                condition=Q(amount_minor__gt=0), name="imports_payopening_positive"
            ),
            models.CheckConstraint(
                condition=Q(basis__in=["aggregate", "detailed"]), name="imports_payopening_basis"
            ),
            models.CheckConstraint(
                condition=Q(basis="aggregate", reference_key="")
                | (Q(basis="detailed") & ~Q(reference_key="")),
                name="imports_payopening_reference",
            ),
        ]

    def __str__(self) -> str:
        return f"opening pay {self.document_id}"


class Cutover(models.Model):
    """From ``cutover_date`` this application is the one authoritative record of ``group``."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    group = models.CharField(max_length=10, choices=GROUPS)
    cutover_date = models.DateField()
    superseded_sources = models.CharField(max_length=300)
    document = models.OneToOneField(PostedDocument, on_delete=models.PROTECT, related_name="+")
    declared_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    declared_at = models.DateTimeField()

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(
                condition=Q(group__in=["stock", "supplier", "cash", "pay"]),
                name="imports_cutover_group",
            ),
            models.UniqueConstraint(fields=["group"], name="imports_cutover_once"),
        ]
        ordering: ClassVar[list[str]] = ["group"]

    def __str__(self) -> str:
        return f"cutover {self.group} {self.cutover_date}"
