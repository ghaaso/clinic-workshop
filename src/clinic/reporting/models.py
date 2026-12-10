"""The one S09 table: each export's manifest and the file itself.

A report is never stored (no warehouse, no cached financial truth). An export is the exception:
what was handed out must be checkable later. A file cannot be rebuilt from its filters and cutoff,
because its first rows carry the time it was generated and the reader's permission scope, and
because a posting can be dated back into a period after the export (G09-03). So the row keeps the
file as it was written (``content``, with its SHA-256), the metric, its definition version, the
filters and cutoff, the envelope, who generated it and when, and ``posted_through``: the latest
recording time of any posted document in the snapshot the file was read from. A later read of
the same filters may differ by what was recorded after that moment. The row is append-only for
every role (migration 0001).
"""

from __future__ import annotations

import uuid
from typing import Any, ClassVar

from django.conf import settings
from django.db import models
from django.db.models import Q


class ReportExport(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    metric = models.CharField(max_length=64)
    definition_version = models.CharField(max_length=16)
    view = models.CharField(max_length=16)
    as_of = models.DateField()
    interval_start = models.DateField(null=True, blank=True)
    filters = models.JSONField(default=dict)
    manifest = models.JSONField(default=dict)
    row_count = models.PositiveIntegerField()
    sha256 = models.CharField(max_length=64)
    content = models.TextField()
    posted_through = models.DateTimeField(null=True, blank=True)
    generated_at = models.DateTimeField()
    generated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    request_id = models.CharField(max_length=64, blank=True)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(
                condition=Q(view__in=["summary", "transactions"]), name="reporting_export_view"
            ),
            models.CheckConstraint(
                condition=Q(sha256__gt="", metric__gt=""), name="reporting_export_identified"
            ),
        ]
        ordering: ClassVar[list[str]] = ["-generated_at", "-id"]

    def __str__(self) -> str:
        return f"{self.metric} as of {self.as_of}"
