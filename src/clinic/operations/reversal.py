"""Controlled reversal of a posted document (data model, "States and controlled correction").

A reversal is one full opposite document with a unique link to the original and its own
posting date, actor and reason. It is refused (DEPENDENT_POSTINGS) while a later posted
document still relies on the original's effects (a consumed receipt layer, an allocation
against its obligation); those are unwound first, in an explicit reviewable sequence, never
cascaded. A reversal is never itself reversed, and a document is reversed at most once.
Only a person who may see the document can reverse it, and the blocking postings are named
only as far as that person may see them (``visibility``).

This module is the one place that composes the inventory and finance ledgers for reversal, so
the kernel stays free of module imports.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from typing import Any

from django.db import transaction

from clinic.finance import ledger as finance_ledger
from clinic.identity.permissions import Authority
from clinic.inventory import ledger as stock_ledger
from clinic.operations.kernel import (
    REVERSAL,
    CommandContext,
    Outcome,
    Posting,
    document_type,
    run_command,
)
from clinic.operations.models import DocumentDependency, PostedDocument
from clinic.operations.visibility import NOT_VISIBLE, can_view, describe
from clinic.shared.errors import ClinicError, ErrorCode

OPERATION = "operations.document.reverse"

logger = logging.getLogger(__name__)

# A module may refuse a reversal its own rules forbid, such as a person reversing a document of
# their own pay (S08). Each check runs under the original's row lock, before anything is posted,
# and raises ClinicError to refuse. Registered by an app's ready().
ReversalCheck = Callable[[CommandContext, PostedDocument], None]
REVERSAL_CHECKS: list[ReversalCheck] = []


def register_reversal_check(check: ReversalCheck) -> ReversalCheck:
    if check not in REVERSAL_CHECKS:
        REVERSAL_CHECKS.append(check)
    return check


# A module may say on the reversal page what reversing one of its documents does beyond the
# opposite lines (kernel follow-up, G08-24; S08: an original accrual's reversal frees its source
# and period, a reduction's reversal raises what is due). A note is registered for one document
# type code and takes the viewer and the document; it returns one plain sentence, or None for no
# note. Document detail (UI-61) asks only for a document the viewer may see and only while it
# shows the viewer the reversal form, so only a holder of the type's reverse capability reads
# it. A note never states amounts: the owning module decides with the viewer's Authority what
# it may say, and anything that would reveal pay figures to someone who may not see them is
# left out. Notes are read-only (they run on GET, outside any command). Registered by an
# app's ready(), for a registered reversible type only (a typo would otherwise hide the note).
# A note that raises or returns something other than text is skipped and logged (its name, the
# document number and the error's class only, never its message): the page and the reversal
# form, with any refusal's reason, are drawn as without it (root gate KF-01).
ReversalNote = Callable[[Authority, PostedDocument], str | None]
REVERSAL_NOTES: dict[str, list[ReversalNote]] = {}


def register_reversal_note(doc_type: str, note: ReversalNote) -> ReversalNote:
    kind = document_type(doc_type)
    if kind is None or kind.reverse_capability is None:
        raise ValueError(
            f"A reversal note needs a registered reversible document type, not {doc_type!r}."
        )
    notes = REVERSAL_NOTES.setdefault(doc_type, [])
    if note not in notes:
        notes.append(note)
    return note


def reversal_notes(authority: Authority, document: PostedDocument) -> list[str]:
    """The registered notes for ``document``'s type, in registration order, blanks dropped."""
    found: list[str] = []
    for note in REVERSAL_NOTES.get(document.doc_type, []):
        name = getattr(note, "__qualname__", type(note).__name__)
        try:
            with transaction.atomic():  # a savepoint: a failed query leaves the page's (KG-03)
                text = note(authority, document)
        except Exception as error:  # one failing note must not break the page
            logger.error(  # no traceback: a message could carry figures
                "Reversal note %s failed for %s (%s); skipped.",
                name, document.number, type(error).__name__,
            )  # fmt: skip
            continue
        if text is not None and not isinstance(text, str):
            logger.error(
                "Reversal note %s returned %s for %s, not text; skipped.",
                name, type(text).__name__, document.number,
            )  # fmt: skip
            continue
        if text and text.strip():
            found.append(" ".join(text.split()))
    return found


def unreversed_dependents(document: PostedDocument) -> list[PostedDocument]:
    """Posted documents that rely on ``document`` and are not reversed themselves."""
    ids = (
        DocumentDependency.objects.filter(depends_on=document)
        .values_list("dependent_id", flat=True)
        .distinct()
    )
    return list(
        PostedDocument.objects.filter(pk__in=ids, reversed_by__isnull=True).order_by("number")
    )


def reverse_document(
    ctx: CommandContext, *, key: object, document_id: uuid.UUID | str, reason: str
) -> Outcome:
    original = PostedDocument.objects.filter(pk=document_id).first()
    # A document the caller may not see answers exactly like a missing one (R12).
    if original is None or not can_view(ctx.authority, original):
        raise ClinicError(ErrorCode.FORBIDDEN, NOT_VISIBLE)
    kind = document_type(original.doc_type)
    if kind is None or kind.reverse_capability is None:
        raise ClinicError(
            ErrorCode.INVALID_VALUE,
            "This kind of document is not reversed here.",
            suggested_next_action="Use the correction its own screen offers.",
        )
    cleaned = " ".join(reason.split())
    if not cleaned:
        raise ClinicError(
            ErrorCode.INVALID_VALUE,
            "Give a reason for the reversal.",
            field_errors={"reason": ["Required."]},
        )

    def body(posting: Posting) -> dict[str, Any]:
        locked = PostedDocument.objects.select_for_update().get(pk=original.pk)
        if locked.purpose == "reverse":
            raise ClinicError(
                ErrorCode.INVALID_VALUE,
                "A reversal is not reversed; post a new document instead.",
            )
        for check in REVERSAL_CHECKS:
            check(ctx, locked)
        reversal = posting.open_document(
            REVERSAL,
            source_kind="document",
            source_id=locked.pk,
            purpose="reverse",
            reason=cleaned,
            reversal_of=locked,
            classification=locked.classification,
        )
        movements = stock_ledger.reverse_stock(posting, locked, reversal)
        journals = finance_ledger.reverse_finance(posting, locked, reversal)
        blocking = unreversed_dependents(locked)
        if blocking:
            raise ClinicError(
                ErrorCode.DEPENDENT_POSTINGS,
                f"Later postings rely on this document: {describe(ctx.authority, blocking)}.",
                suggested_next_action="Reverse those first; nothing was changed.",
            )
        return {
            "reversal_of": locked.number,
            "reversed_movements": len(movements),
            "reversed_journals": journals,
        }

    return run_command(
        ctx,
        operation=OPERATION,
        key=key,
        payload={"document_id": uuid.UUID(str(original.pk)), "reason": cleaned},
        capabilities=(kind.reverse_capability,),
        classification=original.classification,
        body=body,
        restricted=original.classification == "restricted",
    )
