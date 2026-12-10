"""The command kernel: explicit commands with an actor context, idempotency and audit (S02).

Every posting command runs through :func:`run_command` (data model, "Stock posting algorithm
and concurrency", steps 1, 2 and 8; contracts, "Delivery style and command contract"):

1. The actor, capabilities and business clock come from the CommandContext (the session's
   Authority), never from request fields. Capabilities are checked before anything else; a
   refusal is audited and nothing is written.
2. One database transaction. The idempotency key is serialized with a transaction-scoped
   advisory lock, then looked up: the same key with the same canonical payload hash returns the
   committed result (``replayed``), anything else under that key is IDEMPOTENCY_CONFLICT.
3. The command body runs with a :class:`Posting`: it opens the posted document (number, period
   check, source identity: a new key cannot post the same draft twice) and calls the owning
   modules' ledger functions (inventory for stock, finance for journals), which take their
   locks in the documented global order.
4. The audit event and the operation record are written in the same transaction; deferred
   database checks (balanced journals, layer and allocation totals) are forced before commit,
   so a violation surfaces inside the command and rolls everything back.
5. A deadlock or serialization failure rolls back and is retried at most three times with
   jitter under the same key, only when this function owns the transaction; otherwise it is
   RETRYABLE_BUSY. Printing, downloads and notifications happen after commit, never inside.

There are no signals, callbacks or event buses: a command's effects are exactly the calls its
body makes.

A retried attempt runs the body again from the start, so a body must not keep Python-side state
from a rolled-back attempt. Forcing the deferred checks inside an outer transaction also checks
that transaction's earlier writes, and leaves every deferrable constraint deferred afterwards
(review R11).
"""

from __future__ import annotations

import hashlib
import json
import random
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from enum import Enum
from typing import Any, Final

from django.db import IntegrityError, OperationalError, connection, transaction
from django.utils import timezone

from clinic.identity.models import User
from clinic.identity.permissions import Authority
from clinic.operations import faults, periods
from clinic.operations.models import (
    AuditEvent,
    DocumentCounter,
    DocumentDependency,
    OperationRecord,
    PostedDocument,
)
from clinic.shared.errors import ClinicError, ErrorCode
from clinic.shared.money import Currency, Money
from clinic.shared.quantity import Quantity

POLICY_VERSION: Final = "S02-2026-11-03"
MAX_ATTEMPTS: Final = 3
# Namespace of the two-key advisory lock that serializes one idempotency key.
_KEY_LOCK_NAMESPACE: Final = 2002
# Namespace of the per-sender lock that marks a key in flight for its own sender (R7).
_ACTOR_KEY_LOCK_NAMESPACE: Final = 2003


# --- document types ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DocumentType:
    """A kind of posted document: its number prefix, audit classification and the capability
    that may reverse it (``None``: not reversible through the generic reversal command)."""

    code: str
    prefix: str
    classification: str
    reverse_capability: str | None = None
    label: str = ""


_TYPES: dict[str, DocumentType] = {}


def register_document_type(doc_type: DocumentType) -> DocumentType:
    """Register a document type once (owning modules call this at import)."""
    existing = _TYPES.get(doc_type.code)
    if existing is not None and existing != doc_type:
        raise RuntimeError(f"Document type {doc_type.code!r} is registered differently.")
    if any(t.prefix == doc_type.prefix and t.code != doc_type.code for t in _TYPES.values()):
        raise RuntimeError(f"Document prefix {doc_type.prefix!r} is already used.")
    _TYPES[doc_type.code] = doc_type
    return doc_type


def document_type(code: str) -> DocumentType | None:
    return _TYPES.get(code)


# The reversal document every reversible type uses (operations.reversal).
REVERSAL = register_document_type(DocumentType("reversal", "REV", "stock", None, label="Reversal"))
# A reversal takes its original's classification and is numbered within it, so a viewer of one
# classification cannot count another's reversals from gaps in a shared sequence (G02-16).
REVERSAL_PREFIXES: Final = {
    "stock": "REV",
    "finance": "RVF",
    "restricted": "RVR",
    "security": "RVS",
}


# --- context and outcome ----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CommandContext:
    """Who is acting, with what capabilities, at what instant, for which request."""

    authority: Authority
    request_id: str = ""

    @property
    def actor(self) -> User:
        user = self.authority.user
        if user is None or not self.authority.authenticated:
            raise ClinicError(ErrorCode.AUTH_EXPIRED, "Sign in again to continue.")
        return user

    @property
    def at(self) -> datetime:
        return self.authority.at

    @property
    def business_date(self) -> date:
        """Today in the clinic's zone at the command's instant (stamps stay UTC)."""
        return timezone.localdate(self.at)


@dataclass(frozen=True, slots=True)
class Outcome:
    key: uuid.UUID
    operation: str
    document_id: uuid.UUID
    document_number: str
    replayed: bool
    result: Mapping[str, Any] = field(default_factory=dict)

    def to_wire(self) -> dict[str, Any]:
        return {
            "status": "posted",
            "operation_key": str(self.key),
            "document_id": str(self.document_id),
            "document_number": self.document_number,
            "replayed": self.replayed,
            **self.result,
        }


# --- canonical payload hash -------------------------------------------------------------------


def _decimal_text(value: Decimal) -> str:
    """The exact value in plain notation without trailing zeros (no context rounding)."""
    if value == 0:
        return "0"
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def _key(key: object) -> str:
    """Mapping keys are text; a key starting with "$" gets one more, so data never looks like
    one of the type tags below (root gate G02-12)."""
    if not isinstance(key, str):
        raise ClinicError(ErrorCode.INVALID_VALUE, "Payload keys must be text.")
    return "$" + key if key.startswith("$") else key


def _canonical(value: Any) -> Any:
    if value is None or isinstance(value, bool | str):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        raise ClinicError(ErrorCode.INVALID_VALUE, "Amounts and quantities must not be floats.")
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ClinicError(ErrorCode.INVALID_VALUE, "Numbers must be finite.")
        return {"$decimal": _decimal_text(value)}
    if isinstance(value, Quantity):
        return {"$quantity": _canonical(value.amount), "unit": value.unit}
    if isinstance(value, Money):
        return {
            "$money": str(value.minor),
            "currency": value.currency.code,
            "exponent": value.currency.exponent,
        }
    if isinstance(value, Currency):
        return {"$currency": value.code, "exponent": value.exponent}
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise ClinicError(ErrorCode.INVALID_VALUE, "Times must carry a time zone.")
        return {"$datetime": value.astimezone(UTC).isoformat()}
    if isinstance(value, date):
        return {"$date": value.isoformat()}
    if isinstance(value, Enum):
        return _canonical(value.value)
    if isinstance(value, Mapping):
        return {_key(key): _canonical(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_canonical(item) for item in value]
    raise ClinicError(
        ErrorCode.INVALID_VALUE, f"Cannot hash a {type(value).__name__} in a command payload."
    )


def payload_hash(operation: str, payload: Mapping[str, Any]) -> str:
    """SHA-256 of the operation name and the canonical JSON of the payload.

    Equal content hashes equally whatever the key order; ``Decimal("10")`` and
    ``Decimal("10.000000")`` are one number, but text is hashed as written ("10" and "10.0"
    differ), so a typed command parses quantities and amounts into Decimal, Quantity or Money
    before hashing (review R8). A float anywhere is refused. Decimals keep every digit (no
    rounding to the context precision), money carries its exponent, mapping keys must be text,
    and a key that starts with "$" is escaped so it cannot pose as a type tag (G02-12).
    """
    body = json.dumps(
        {"operation": operation, "payload": _canonical(payload)},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def parse_key(key: object) -> uuid.UUID:
    if isinstance(key, uuid.UUID):
        return key
    if isinstance(key, str) and len(key) <= 40:
        try:
            return uuid.UUID(key)
        except ValueError:
            pass
    raise ClinicError(
        ErrorCode.INVALID_VALUE,
        "The operation key must be a UUID.",
        field_errors={"idempotency_key": ["Must be a UUID."]},
    )


# --- the posting handed to command bodies -----------------------------------------------------


class Posting:
    """State of one command inside its transaction: opened documents and checkpoints."""

    def __init__(self, ctx: CommandContext, key: uuid.UUID, operation: str) -> None:
        self.ctx = ctx
        self.key = key
        self.operation = operation
        self.documents: list[PostedDocument] = []

    def checkpoint(self, name: str) -> None:
        faults.checkpoint(name)

    def open_document(
        self,
        doc_type: DocumentType,
        *,
        source_kind: str,
        source_id: uuid.UUID,
        purpose: str = "post",
        occurred_at: datetime | None = None,
        source_date: date | None = None,
        posting_date: date | None = None,
        reason: str = "",
        created_by: User | None = None,
        reversal_of: PostedDocument | None = None,
        classification: str | None = None,
    ) -> PostedDocument:
        """Insert the posted-document header (the first write of every posting).

        ``posting_date`` defaults to today's business date and must lie in an open period and
        not in the future; ``occurred_at`` and ``source_date`` may be earlier, even in a closed
        period, because they are history, not booking dates.
        """
        if _TYPES.get(doc_type.code) != doc_type:
            raise RuntimeError(f"Document type {doc_type.code!r} is not registered.")
        if classification is not None and doc_type is not REVERSAL:
            raise RuntimeError("Only a reversal takes its classification from the original.")
        today = self.ctx.business_date
        booking = posting_date or today
        if booking > today:
            raise ClinicError(
                ErrorCode.INVALID_VALUE,
                "A posting date cannot be in the future.",
                field_errors={"posting_date": ["Use today or an earlier open date."]},
            )
        occurred = occurred_at or self.ctx.at
        if occurred > self.ctx.at:
            raise ClinicError(
                ErrorCode.INVALID_VALUE,
                "The event time cannot be in the future.",
                field_errors={"occurred_at": ["Use the time it happened."]},
            )
        periods.require_open(booking)
        prefix = doc_type.prefix
        if doc_type is REVERSAL:
            prefix = REVERSAL_PREFIXES[classification or doc_type.classification]
        number = _next_number(prefix)
        try:
            with transaction.atomic():
                document = PostedDocument.objects.create(
                    number=number,
                    doc_type=doc_type.code,
                    classification=classification or doc_type.classification,
                    source_kind=source_kind,
                    source_id=source_id,
                    purpose=purpose,
                    occurred_at=occurred,
                    source_date=source_date,
                    posting_date=booking,
                    posted_at=self.ctx.at,
                    created_by=created_by or self.ctx.actor,
                    posted_by=self.ctx.actor,
                    reason=reason[:300],
                    policy_version=POLICY_VERSION,
                    reversal_of=reversal_of,
                    operation_key=self.key,
                    request_id=self.ctx.request_id[:64],
                )
        except IntegrityError:
            existing = PostedDocument.objects.filter(
                source_kind=source_kind, source_id=source_id, purpose=purpose
            ).first()
            if existing is None:
                raise
            what = "reversed" if purpose == "reverse" else "posted"
            raise ClinicError(
                ErrorCode.VERSION_CONFLICT,
                f"This was already {what} as {existing.number}.",
                suggested_next_action="Open the posted document instead of posting again.",
            ) from None
        self.documents.append(document)
        faults.checkpoint("after_document")
        return document

    def require_own(self, document: PostedDocument) -> None:
        """Ledgers write only under a document this command opened (review R3): effects are
        never appended to a document committed earlier."""
        if not any(own.pk == document.pk for own in self.documents):
            raise RuntimeError(f"Document {document.number} was not opened by this command.")

    def depends_on(self, dependent: PostedDocument, other: PostedDocument, kind: str) -> None:
        """Record that ``dependent`` relies on an effect of ``other`` (reversal guard)."""
        if dependent.pk == other.pk:
            return
        DocumentDependency.objects.bulk_create(
            [DocumentDependency(dependent=dependent, depends_on=other, kind=kind)],
            ignore_conflicts=True,
        )


def _next_number(prefix: str) -> str:
    DocumentCounter.objects.bulk_create([DocumentCounter(prefix=prefix)], ignore_conflicts=True)
    with connection.cursor() as cursor:
        cursor.execute(
            "UPDATE clinic_operations_documentcounter SET last_value = last_value + 1 "
            "WHERE prefix = %s RETURNING last_value",
            [prefix],
        )
        value = cursor.fetchone()[0]
    return f"{prefix}-{value:06d}"


# --- running a command ------------------------------------------------------------------------

Body = Callable[[Posting], Mapping[str, Any]]


def record_refusal(
    ctx: CommandContext, *, operation: str, classification: str, capabilities: Sequence[str]
) -> None:
    """Audit a refused command (nothing else is written)."""
    AuditEvent.objects.create(
        at=ctx.at,
        action=operation,
        outcome="denied",
        classification=classification,
        actor=ctx.authority.user if ctx.authority.authenticated else None,
        request_id=ctx.request_id[:64],
        change={"needs": sorted(capabilities)},
    )


def advisory_xact_lock(namespace: int, key: str) -> None:
    """Take the transaction-scoped advisory lock of ``key`` in ``namespace``.

    One 64-bit lock key, ``hashtextextended(key, namespace)`` (kernel follow-up, G02-20): the
    earlier two-key form ``(namespace, hashtext(key))`` hashed the key to 32 bits, so two
    unrelated keys could share a lock (the staging rig found such a pair in under a second,
    F-S02-2). A shared lock only serializes unrelated work, it never merges it; at 64 bits the
    chance is negligible. The namespace is the hash seed, so equal keys of two namespaces differ.
    """
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, %s))", [key, namespace])


def try_advisory_xact_lock(namespace: int, key: str) -> bool:
    """``advisory_xact_lock`` without waiting: True if this transaction now holds it."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_try_advisory_xact_lock(hashtextextended(%s, %s))", [key, namespace]
        )
        return bool(cursor.fetchone()[0])


def _actor_key(key: uuid.UUID, actor: User) -> str:
    return f"{actor.pk}:{key}"


def _lock_key(key: uuid.UUID, actor: User) -> None:
    """Serialize the key (every sender), then mark it in flight for its own sender only, so the
    status screen can ask about one person's key without learning about anyone else's (R7)."""
    advisory_xact_lock(_KEY_LOCK_NAMESPACE, str(key))
    advisory_xact_lock(_ACTOR_KEY_LOCK_NAMESPACE, _actor_key(key, actor))


def key_in_flight(key: uuid.UUID, actor: User) -> bool:
    """True while a transaction is running ``actor``'s command under ``key`` (not committed).

    The lock is on a 64-bit hash (G02-20), so a collision that reports "in progress" for a key
    that is not is negligible; the status screen would simply ask the person to check again.
    """
    with transaction.atomic():
        acquired = try_advisory_xact_lock(_ACTOR_KEY_LOCK_NAMESPACE, _actor_key(key, actor))
    return not acquired


def _replay(record: OperationRecord, ctx: CommandContext, operation: str, digest: str) -> Outcome:
    if record.actor_id != ctx.actor.pk or record.operation != operation:
        # Someone else's key, or another command's: say nothing about what it posted.
        raise ClinicError(
            ErrorCode.IDEMPOTENCY_CONFLICT,
            "This operation key was already used for a different command.",
            suggested_next_action="Use a new key only for an intentionally new command.",
        )
    if record.payload_sha256 != digest:
        raise ClinicError(
            ErrorCode.IDEMPOTENCY_CONFLICT,
            "This operation key was already used with different content.",
            suggested_next_action="Inspect the original; use a new key only for a new command.",
        )
    document = record.document
    return Outcome(
        key=record.key,
        operation=record.operation,
        document_id=document.pk,
        document_number=document.number,
        replayed=True,
        result=dict(record.result),
    )


RETRYABLE_STATES: Final = frozenset({"40001", "40P01"})


def _is_retryable(error: BaseException) -> bool:
    cause = error.__cause__
    # Serialization failure and deadlock (SQLSTATE class 40); psycopg 3 does not make them
    # subclasses of a common class, so the state code decides.
    return getattr(cause, "sqlstate", None) in RETRYABLE_STATES


def force_deferred_checks() -> None:
    """Run every pending deferred constraint now, inside the command, instead of at COMMIT.

    The balanced-journal, layer and allocation checks are DEFERRABLE INITIALLY DEFERRED; this
    makes their violations raise here (and roll the command back) even when the command runs
    inside an outer transaction such as a test.
    """
    with connection.cursor() as cursor:
        cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
        cursor.execute("SET CONSTRAINTS ALL DEFERRED")


def run_command(
    ctx: CommandContext,
    *,
    operation: str,
    key: object,
    payload: Mapping[str, Any],
    capabilities: Sequence[str],
    classification: str,
    body: Body,
    restricted: bool = False,
) -> Outcome:
    """Run ``body`` once per idempotency key, atomically with its audit event and record."""
    operation_key = parse_key(key)
    actor = ctx.actor
    try:
        ctx.authority.require(*capabilities)
    except ClinicError as error:
        if error.code is ErrorCode.FORBIDDEN:
            record_refusal(
                ctx, operation=operation, classification=classification, capabilities=capabilities
            )
        raise
    digest = payload_hash(operation, payload)
    owns_transaction = not connection.in_atomic_block
    attempts = MAX_ATTEMPTS if owns_transaction else 1
    for attempt in range(1, attempts + 1):
        try:
            with transaction.atomic():
                _lock_key(operation_key, actor)
                existing = OperationRecord.objects.filter(pk=operation_key).first()
                if existing is not None:
                    return _replay(existing, ctx, operation, digest)
                posting = Posting(ctx, operation_key, operation)
                result = dict(body(posting))
                if not posting.documents:
                    raise RuntimeError(f"Command {operation!r} posted no document.")
                primary = posting.documents[0]
                for document in posting.documents:
                    AuditEvent.objects.create(
                        at=ctx.at,
                        action=operation,
                        outcome="ok",
                        classification=document.classification,
                        actor=actor,
                        document=document,
                        operation_key=operation_key,
                        request_id=ctx.request_id[:64],
                        reason=document.reason,
                        change={"number": document.number, "doc_type": document.doc_type},
                    )
                faults.checkpoint("after_audit")
                OperationRecord.objects.create(
                    key=operation_key,
                    operation=operation,
                    payload_sha256=digest,
                    actor=actor,
                    document=primary,
                    result={} if restricted else result,
                    restricted=restricted,
                    committed_at=ctx.at,
                    request_id=ctx.request_id[:64],
                )
                faults.checkpoint("after_operation_record")
                force_deferred_checks()
                faults.checkpoint("before_commit")
                return Outcome(
                    key=operation_key,
                    operation=operation,
                    document_id=primary.pk,
                    document_number=primary.number,
                    replayed=False,
                    result={} if restricted else result,
                )
        except OperationalError as error:
            if not _is_retryable(error):
                raise
            if attempt == attempts:
                raise ClinicError(
                    ErrorCode.RETRYABLE_BUSY,
                    "The clinic database was busy; nothing was posted.",
                    suggested_next_action="Retry with the same operation key.",
                ) from None
            time.sleep(random.uniform(0.05, 0.2) * attempt)  # noqa: S311 - jitter, not security
    raise AssertionError("unreachable")
