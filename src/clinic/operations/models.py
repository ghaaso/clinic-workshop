"""Operations records: the clinic configuration row (S01) and the posting kernel (S02).

ClinicConfig is the one configuration row of the installation (no multi-tenancy). The timezone
and currency are owned by the deployment environment (D00-17, Q-04); the row records the
clinic's name and a snapshot of those two so a mismatch between the database and the running
settings is detected rather than assumed away. Since S02 a database trigger keeps the snapshot
fixed (G00-08: one currency for every stored amount).

S02 adds the records every posting command shares (docs/application/s02-decision-record.md):
the posted-document header, document numbers, dependencies between documents, idempotency
records, the audit trail, period control, leased jobs, the draft lifecycle and the staged
import schema. Posted records are append-only for the runtime role: grants and triggers in
migration 0004 refuse UPDATE and DELETE.
"""

from __future__ import annotations

import uuid
from typing import Any, ClassVar

from django.conf import settings
from django.db import models
from django.db.models import F, Q


class ClinicConfig(models.Model):
    singleton = models.BooleanField(default=True, editable=False)
    clinic_name = models.CharField(max_length=120)
    time_zone = models.CharField(max_length=64)
    currency_code = models.CharField(max_length=3)
    currency_exponent = models.PositiveSmallIntegerField()
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(
                condition=Q(singleton=True), name="operations_clinicconfig_is_singleton"
            ),
            models.UniqueConstraint(fields=["singleton"], name="operations_clinicconfig_one_row"),
            models.CheckConstraint(
                condition=Q(currency_exponent__lte=4), name="operations_clinicconfig_exponent"
            ),
        ]

    def __str__(self) -> str:
        return self.clinic_name


CLASSIFICATIONS = [
    ("stock", "stock"),
    ("finance", "finance"),
    ("restricted", "restricted"),
    ("security", "security"),
]
CLASSIFICATION_NAMES = [name for name, _ in CLASSIFICATIONS]
PURPOSES = [("post", "post"), ("reverse", "reverse")]


class PostedDocument(models.Model):
    """The durable header of one posting: number, who, when, why, and its reversal link.

    ``occurred_at`` and ``source_date`` record when the event happened and the external
    document's date (either may lie in a closed period); ``posting_date`` is the open-period
    business date the effects are booked on. A posted document never changes: "reversed" is
    derived from a later reversal document that points at it (``reversal_of``, unique).
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    number = models.CharField(max_length=24, unique=True)
    doc_type = models.CharField(max_length=40)
    classification = models.CharField(max_length=12, choices=CLASSIFICATIONS)
    source_kind = models.CharField(max_length=40)
    source_id = models.UUIDField()
    purpose = models.CharField(max_length=8, choices=PURPOSES, default="post")
    occurred_at = models.DateTimeField()
    source_date = models.DateField(null=True, blank=True)
    posting_date = models.DateField()
    posted_at = models.DateTimeField()
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    posted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    reason = models.CharField(max_length=300, blank=True)
    policy_version = models.CharField(max_length=32)
    reversal_of = models.OneToOneField(
        "self", on_delete=models.PROTECT, null=True, blank=True, related_name="reversed_by"
    )
    operation_key = models.UUIDField()
    request_id = models.CharField(max_length=64, blank=True)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            # One posting per source draft and purpose: a new idempotency key cannot post the
            # same draft again, and a document is reversed at most once.
            models.UniqueConstraint(
                fields=["source_kind", "source_id", "purpose"],
                name="operations_document_one_per_source",
            ),
            models.CheckConstraint(
                condition=Q(purpose__in=["post", "reverse"]), name="operations_document_purpose"
            ),
            models.CheckConstraint(
                condition=(Q(purpose="reverse") & Q(reversal_of__isnull=False))
                | (Q(purpose="post") & Q(reversal_of__isnull=True)),
                name="operations_document_reversal_link",
            ),
            models.CheckConstraint(
                condition=Q(classification__in=CLASSIFICATION_NAMES),
                name="operations_document_classification",
            ),
        ]
        indexes: ClassVar[list[Any]] = [
            models.Index(fields=["posted_at", "id"], name="operations_document_posted"),
            models.Index(fields=["posting_date"], name="operations_document_date"),
            models.Index(fields=["operation_key"], name="operations_document_key"),
        ]
        ordering: ClassVar[list[str]] = ["-posted_at", "-id"]

    def __str__(self) -> str:
        return self.number

    @property
    def is_reversed(self) -> bool:
        return PostedDocument.objects.filter(reversal_of_id=self.pk).exists()

    @property
    def status(self) -> str:
        if self.purpose == "reverse":
            return "posted (reversal)"
        return "reversed" if self.is_reversed else "posted"


class DocumentCounter(models.Model):
    """Last number used per document prefix; numbers may have gaps and are never reused."""

    prefix = models.CharField(max_length=8, primary_key=True)
    last_value = models.BigIntegerField(default=0)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(
                condition=Q(last_value__gte=0), name="operations_counter_nonnegative"
            )
        ]

    def __str__(self) -> str:
        return f"{self.prefix}-{self.last_value}"


class DocumentDependency(models.Model):
    """``dependent`` relies on an effect of ``depends_on`` (it consumed a receipt layer, it
    allocated against an obligation). ``depends_on`` cannot be reversed while ``dependent`` is
    posted and not itself reversed: dependent effects are unwound first, never cascaded."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    dependent = models.ForeignKey(
        PostedDocument, on_delete=models.PROTECT, related_name="dependencies"
    )
    depends_on = models.ForeignKey(
        PostedDocument, on_delete=models.PROTECT, related_name="dependents"
    )
    kind = models.CharField(max_length=32)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.UniqueConstraint(
                fields=["dependent", "depends_on", "kind"], name="operations_dependency_unique"
            ),
            models.CheckConstraint(
                condition=~Q(dependent=F("depends_on")), name="operations_dependency_not_self"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.dependent_id} {self.kind} {self.depends_on_id}"


class OperationRecord(models.Model):
    """One committed command per idempotency key, kept for the document retention period.

    The canonical payload hash decides replay (same key and hash returns this result) versus
    conflict. ``result`` never holds restricted (salary) values: a restricted command stores
    only the document reference and the caller re-reads it under its own permissions.
    """

    key = models.UUIDField(primary_key=True)
    operation = models.CharField(max_length=64)
    payload_sha256 = models.CharField(max_length=64)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    document = models.ForeignKey(PostedDocument, on_delete=models.PROTECT, related_name="+")
    result = models.JSONField(default=dict, blank=True)
    restricted = models.BooleanField(default=False)
    committed_at = models.DateTimeField()
    request_id = models.CharField(max_length=64, blank=True)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(
                condition=Q(payload_sha256__regex=r"^[0-9a-f]{64}$"),
                name="operations_operation_hash_hex",
            ),
            models.CheckConstraint(
                condition=Q(restricted=False) | Q(result={}),
                name="operations_operation_restricted_no_result",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.operation} {self.key}"


class AuditEvent(models.Model):
    """Append-only audit trail of posted commands, refusals and controls.

    ``classification`` decides who may read the event (operations.history): stock, finance,
    restricted (pay) or security. ``change`` is a minimal structured summary; it never carries
    secrets, full salary payloads or uploaded file contents.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    at = models.DateTimeField()
    action = models.CharField(max_length=64)
    outcome = models.CharField(max_length=8)
    classification = models.CharField(max_length=12, choices=CLASSIFICATIONS)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )
    actor_label = models.CharField(max_length=64, blank=True)
    document = models.ForeignKey(
        PostedDocument, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    operation_key = models.UUIDField(null=True, blank=True)
    request_id = models.CharField(max_length=64, blank=True)
    reason = models.CharField(max_length=300, blank=True)
    change = models.JSONField(default=dict, blank=True)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(
                condition=Q(outcome__in=["ok", "denied"]), name="operations_audit_outcome"
            ),
            models.CheckConstraint(
                condition=Q(classification__in=CLASSIFICATION_NAMES),
                name="operations_audit_classification",
            ),
        ]
        indexes: ClassVar[list[Any]] = [
            models.Index(fields=["at", "id"], name="operations_audit_at"),
            models.Index(fields=["actor", "at"], name="operations_audit_actor"),
        ]
        ordering: ClassVar[list[str]] = ["-at", "-id"]

    def __str__(self) -> str:
        return f"{self.action} ({self.outcome})"


class PeriodControl(models.Model):
    """The single period-control row: everything on or before ``closed_through`` is closed.

    Posting locks this row FOR SHARE (the document insert trigger does it, whatever code path
    inserts) and closing locks it FOR UPDATE, so a close waits for in-flight postings and later
    postings see the new boundary. ``closed_through`` only moves forward; nothing reopens a
    period automatically.
    """

    singleton = models.BooleanField(default=True, editable=False)
    closed_through = models.DateField(null=True, blank=True)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(
                condition=Q(singleton=True), name="operations_periodcontrol_is_singleton"
            ),
            models.UniqueConstraint(fields=["singleton"], name="operations_periodcontrol_one_row"),
        ]

    def __str__(self) -> str:
        return f"closed through {self.closed_through or 'nothing'}"


class PeriodClose(models.Model):
    """Append-only history of period closes."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    closed_through = models.DateField()
    previous = models.DateField(null=True, blank=True)
    closed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    at = models.DateTimeField()
    reason = models.CharField(max_length=300)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(
                condition=Q(previous__isnull=True) | Q(closed_through__gt=F("previous")),
                name="operations_periodclose_forward",
            )
        ]
        ordering: ClassVar[list[str]] = ["-at"]

    def __str__(self) -> str:
        return f"closed through {self.closed_through}"


JOB_STATES = [("queued", "queued"), ("running", "running"), ("done", "done"), ("dead", "dead")]


class Job(models.Model):
    """A durable background job run by one leased worker (no Redis or Celery; A11).

    A worker claims a due job with SKIP LOCKED and gets a fresh ``lease_token``; only the
    holder of the current token may finish it. A crashed worker's lease expires and the job is
    claimed again (``attempts`` counts claims); after ``max_attempts`` it is dead and listed.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    kind = models.CharField(max_length=64)
    payload = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=8, choices=JOB_STATES, default="queued")
    restricted = models.BooleanField(default=False)
    attempts = models.PositiveIntegerField(default=0)
    max_attempts = models.PositiveIntegerField(default=3)
    run_after = models.DateTimeField()
    lease_owner = models.CharField(max_length=64, blank=True)
    lease_token = models.UUIDField(null=True, blank=True)
    lease_expires_at = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=300, blank=True)
    result = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField()
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(
                condition=Q(status__in=["queued", "running", "done", "dead"]),
                name="operations_job_status",
            ),
            models.CheckConstraint(
                condition=Q(max_attempts__gte=1), name="operations_job_max_attempts"
            ),
            models.CheckConstraint(
                condition=~Q(status="running")
                | (Q(lease_token__isnull=False) & Q(lease_expires_at__isnull=False)),
                name="operations_job_running_has_lease",
            ),
        ]
        indexes: ClassVar[list[Any]] = [
            models.Index(fields=["status", "run_after"], name="operations_job_due"),
            models.Index(fields=["status", "lease_expires_at"], name="operations_job_lease"),
        ]

    def __str__(self) -> str:
        return f"{self.kind} ({self.status})"


DRAFT_STATES = [("draft", "draft"), ("posted", "posted"), ("abandoned", "abandoned")]


class DraftDocument(models.Model):
    """Common draft lifecycle: DRAFT -> POSTED, or ABANDONED; every edit raises ``version``.

    Concrete draft tables (S02's ImportBatch; S03's receipts and later documents) inherit this.
    Edits and posting go through operations.drafts, which locks the row and compares the
    expected version, so two editors cannot both win and a posted draft never changes.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    status = models.CharField(max_length=10, choices=DRAFT_STATES, default="draft")
    version = models.PositiveIntegerField(default=1)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    created_at = models.DateTimeField()
    updated_at = models.DateTimeField()
    posted_document = models.OneToOneField(
        PostedDocument, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    abandon_reason = models.CharField(max_length=300, blank=True)

    class Meta:
        abstract = True


IMPORT_KINDS = [("opening_stock", "opening_stock"), ("opening_balance", "opening_balance")]


class ImportBatch(DraftDocument):
    """A staged import file (schema for S10): original hash, mapping version, status.

    Rows are validated and approved here and posted later only through typed commands;
    nothing inserts into a ledger directly. The same file (kind and SHA-256) can be staged once
    unless the earlier batch was abandoned.
    """

    kind = models.CharField(max_length=24, choices=IMPORT_KINDS)
    source_name = models.CharField(max_length=200)
    source_sha256 = models.CharField(max_length=64)
    mapping_version = models.CharField(max_length=32)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.UniqueConstraint(
                fields=["kind", "source_sha256"],
                condition=~Q(status="abandoned"),
                name="operations_import_file_once",
            ),
            models.CheckConstraint(
                condition=Q(source_sha256__regex=r"^[0-9a-f]{64}$"),
                name="operations_import_hash_hex",
            ),
            models.CheckConstraint(
                condition=Q(status__in=["draft", "posted", "abandoned"]),
                name="operations_import_status",
            ),
            models.CheckConstraint(
                condition=(Q(status="posted") & Q(posted_document__isnull=False))
                | (~Q(status="posted") & Q(posted_document__isnull=True)),
                name="operations_import_posted_link",
            ),
            models.CheckConstraint(
                condition=Q(kind__in=["opening_stock", "opening_balance"]),
                name="operations_import_kind",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.kind} {self.source_name}"


class ImportRow(models.Model):
    """One source row of a staged import with its validation result."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    batch = models.ForeignKey(ImportBatch, on_delete=models.PROTECT, related_name="rows")
    row_number = models.PositiveIntegerField()
    source_key = models.CharField(max_length=128)
    data = models.JSONField(default=dict)
    valid = models.BooleanField(null=True)
    errors = models.JSONField(default=list, blank=True)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.UniqueConstraint(
                fields=["batch", "row_number"], name="operations_importrow_unique"
            ),
            models.CheckConstraint(
                condition=Q(row_number__gte=1), name="operations_importrow_number"
            ),
        ]
        ordering: ClassVar[list[str]] = ["row_number"]

    def __str__(self) -> str:
        return f"row {self.row_number}"


REAL_DATA_SCOPES = [
    ("opening_imports", "opening imports"),
    ("staff_records", "staff and pay records"),
]
REAL_DATA_SCOPE_NAMES = [name for name, _ in REAL_DATA_SCOPES]


class RealDataAuthorization(models.Model):
    """One change of the owner's authorization of real data in one scope (D11-18).

    Append-only, and written only by the migrator role from the server console
    (``manage.py real_data``): the runtime role, which every web request uses, may read it and
    nothing else (migration 0007). The latest row of a scope is its state; a scope without a row
    is off. Database triggers read it through ``clinic_real_data_allowed(scope)``.
    """

    id = models.BigAutoField(primary_key=True)
    scope = models.CharField(max_length=24, choices=REAL_DATA_SCOPES)
    state = models.CharField(max_length=3, choices=[("on", "on"), ("off", "off")])
    at = models.DateTimeField()
    authorized_by = models.CharField(max_length=120)
    reason = models.CharField(max_length=300)
    console_user = models.CharField(max_length=64, blank=True)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(
                condition=Q(scope__in=REAL_DATA_SCOPE_NAMES), name="operations_realdata_scope"
            ),
            models.CheckConstraint(
                condition=Q(state__in=["on", "off"]), name="operations_realdata_state"
            ),
            models.CheckConstraint(
                condition=~Q(authorized_by="") & ~Q(reason=""), name="operations_realdata_said"
            ),
        ]
        indexes: ClassVar[list[Any]] = [
            models.Index(fields=["scope", "id"], name="operations_realdata_latest"),
        ]

    def __str__(self) -> str:
        return f"{self.scope} {self.state}"
