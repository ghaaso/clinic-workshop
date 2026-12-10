"""Attachments (S03): supporting files such as a supplier invoice photo or scan.

The data model's ``documents: Attachment``: an opaque storage key, SHA-256, media type, size,
the source file name, who uploaded it, and its state. Content never changes once stored (the
file is written once under its key; the row's content columns are refused any change by a
trigger). A file is "staged" when uploaded and "attached" once a record that owns it (a
delivery check) links it; only staged files past their expiry are ever removed. There are no
public URLs: a file is read only through the screen of the record it is attached to, under
that record's capabilities.
"""

from __future__ import annotations

import uuid
from typing import Any, ClassVar

from django.conf import settings
from django.db import models
from django.db.models import Q

ATTACHMENT_STATES = [("staged", "staged"), ("attached", "attached")]
MEDIA_TYPES = ["application/pdf", "image/jpeg", "image/png"]
PURPOSES = [("supplier_invoice", "supplier_invoice")]


class Attachment(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    storage_key = models.CharField(max_length=64, unique=True)
    sha256 = models.CharField(max_length=64)
    media_type = models.CharField(max_length=40)
    size_bytes = models.PositiveIntegerField()
    source_name = models.CharField(max_length=120)
    purpose = models.CharField(max_length=24, choices=PURPOSES)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    uploaded_at = models.DateTimeField()
    status = models.CharField(max_length=10, choices=ATTACHMENT_STATES, default="staged")
    expires_at = models.DateTimeField()
    attached_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(
                condition=Q(sha256__regex=r"^[0-9a-f]{64}$"), name="documents_sha256_hex"
            ),
            models.CheckConstraint(
                condition=Q(storage_key__regex=r"^[0-9a-f]{32}$"), name="documents_key_opaque"
            ),
            models.CheckConstraint(
                condition=Q(media_type__in=MEDIA_TYPES), name="documents_media_type"
            ),
            models.CheckConstraint(condition=Q(size_bytes__gt=0), name="documents_not_empty"),
            models.CheckConstraint(
                condition=Q(purpose__in=["supplier_invoice"]), name="documents_purpose"
            ),
            models.CheckConstraint(
                condition=(Q(status="staged") & Q(attached_at__isnull=True))
                | (Q(status="attached") & Q(attached_at__isnull=False)),
                name="documents_attached_state",
            ),
        ]
        indexes: ClassVar[list[Any]] = [
            models.Index(fields=["status", "expires_at"], name="documents_staged_expiry"),
        ]

    def __str__(self) -> str:
        return f"{self.source_name} ({self.status})"
