"""Draft versioning: edit a draft only at the version you saw; post it exactly once.

A draft (any concrete subclass of ``DraftDocument``) is saved work with no stock or money
effect. Every edit locks the row, compares the expected version and raises it by one; a stale
version is VERSION_CONFLICT (no last-write-wins). Posting claims the draft the same way inside
the posting transaction, links the posted document and raises the version again, so a second
attempt, with the old version or a new idempotency key, finds it already posted.
"""

from __future__ import annotations

from django.db import transaction

from clinic.operations.models import DraftDocument, PostedDocument
from clinic.shared.errors import ClinicError, ErrorCode


def _conflict(message: str) -> ClinicError:
    return ClinicError(
        ErrorCode.VERSION_CONFLICT,
        message,
        suggested_next_action="Reload the draft and compare your entries before saving again.",
    )


def lock_draft[D: DraftDocument](model: type[D], draft_id: object, expected_version: int) -> D:
    """The draft row locked FOR UPDATE, still a draft and at ``expected_version``.

    Call inside a transaction (the posting command's, or :func:`edit_draft`'s).
    """
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError("lock_draft must run inside a transaction.")
    draft = model._default_manager.select_for_update().filter(pk=draft_id).first()
    if draft is None:
        raise ClinicError(ErrorCode.FORBIDDEN, "You cannot perform or view this.")
    if draft.status == "posted":
        number = draft.posted_document.number if draft.posted_document else "a document"
        raise _conflict(f"This draft was already posted as {number}.")
    if draft.status != "draft":
        raise _conflict("This draft was abandoned.")
    if draft.version != expected_version:
        raise _conflict("Someone else changed this draft.")
    return draft


def save_edit(draft: DraftDocument, *, at: object, fields: list[str]) -> None:
    """Save a locked draft's changed ``fields`` and raise its version."""
    draft.version += 1
    draft.updated_at = at  # type: ignore[assignment]
    draft.save(update_fields=[*fields, "version", "updated_at"])


def mark_posted(draft: DraftDocument, document: PostedDocument, *, at: object) -> None:
    """Link the locked draft to the document that posted it (same transaction)."""
    draft.status = "posted"
    draft.posted_document = document
    save_edit(draft, at=at, fields=["status", "posted_document"])


def abandon(draft: DraftDocument, *, at: object, reason: str) -> None:
    """Soft-delete a locked draft; it keeps its history and can no longer be posted."""
    cleaned = " ".join(reason.split())
    if not cleaned:
        raise ClinicError(
            ErrorCode.INVALID_VALUE,
            "Give a reason for abandoning the draft.",
            field_errors={"reason": ["Required."]},
        )
    draft.status = "abandoned"
    draft.abandon_reason = cleaned[:300]
    save_edit(draft, at=at, fields=["status", "abandon_reason"])
