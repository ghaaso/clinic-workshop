"""Typed business errors and the shared error envelope.

Owner: shared kernel (architecture.md, "Module ownership"). The codes, HTTP statuses and
retry flags follow the error table in docs/technical-plan/contracts-and-permissions.md;
a test keeps the two in step. Envelopes never carry stack traces, SQL or salary values.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Final


class ErrorCode(StrEnum):
    UNIT_PRECISION = "UNIT_PRECISION"
    RECEIPT_SPLIT = "RECEIPT_SPLIT"
    INSUFFICIENT_STOCK = "INSUFFICIENT_STOCK"
    BATCH_NOT_USABLE = "BATCH_NOT_USABLE"
    COUNT_IN_PROGRESS = "COUNT_IN_PROGRESS"
    COUNT_STALE = "COUNT_STALE"
    VERSION_CONFLICT = "VERSION_CONFLICT"
    IDEMPOTENCY_CONFLICT = "IDEMPOTENCY_CONFLICT"
    ALLOCATION_EXCEEDS_DUE = "ALLOCATION_EXCEEDS_DUE"
    DEPENDENT_POSTINGS = "DEPENDENT_POSTINGS"
    PERIOD_CLOSED = "PERIOD_CLOSED"
    FORBIDDEN = "FORBIDDEN"
    RETRYABLE_BUSY = "RETRYABLE_BUSY"
    AUTH_EXPIRED = "AUTH_EXPIRED"
    # PROPOSED 2026-11-01 (notebook reconciliation).
    RECONCILIATION_INCOMPLETE = "RECONCILIATION_INCOMPLETE"
    BILL_LINE_ASSIGNED = "BILL_LINE_ASSIGNED"
    # PROPOSED 2026-11-06 (kernel follow-up, G05-24): the maker of a record asked to review,
    # apply or post it; a second person may. Not yet in the contract table.
    SEPARATION_REQUIRED = "SEPARATION_REQUIRED"
    # Kernel codes for invariants the shared types enforce; not yet in the contract table.
    UNIT_MISMATCH = "UNIT_MISMATCH"
    CURRENCY_MISMATCH = "CURRENCY_MISMATCH"
    VALUE_OUT_OF_RANGE = "VALUE_OUT_OF_RANGE"
    INVALID_VALUE = "INVALID_VALUE"


class WarningCode(StrEnum):
    """Warnings never block a command; they are returned beside a successful result."""

    # PROPOSED 2026-11-01: an item already has an order line that was not supplied.
    OPEN_ORDER_LINE = "OPEN_ORDER_LINE"


@dataclass(frozen=True, slots=True)
class ErrorSpec:
    http_status: int
    retryable: bool


# FORBIDDEN may also be rendered as a non-enumerating 404 by the route; 403 is the default.
ERROR_SPECS: Final[Mapping[ErrorCode, ErrorSpec]] = MappingProxyType(
    {
        ErrorCode.UNIT_PRECISION: ErrorSpec(422, retryable=False),
        ErrorCode.RECEIPT_SPLIT: ErrorSpec(422, retryable=False),
        ErrorCode.INSUFFICIENT_STOCK: ErrorSpec(409, retryable=False),
        ErrorCode.BATCH_NOT_USABLE: ErrorSpec(422, retryable=False),
        ErrorCode.COUNT_IN_PROGRESS: ErrorSpec(409, retryable=False),
        ErrorCode.COUNT_STALE: ErrorSpec(409, retryable=False),
        ErrorCode.VERSION_CONFLICT: ErrorSpec(409, retryable=False),
        ErrorCode.IDEMPOTENCY_CONFLICT: ErrorSpec(409, retryable=False),
        ErrorCode.ALLOCATION_EXCEEDS_DUE: ErrorSpec(422, retryable=False),
        ErrorCode.DEPENDENT_POSTINGS: ErrorSpec(409, retryable=False),
        ErrorCode.PERIOD_CLOSED: ErrorSpec(409, retryable=False),
        ErrorCode.FORBIDDEN: ErrorSpec(403, retryable=False),
        ErrorCode.RETRYABLE_BUSY: ErrorSpec(503, retryable=True),
        ErrorCode.AUTH_EXPIRED: ErrorSpec(401, retryable=False),
        ErrorCode.RECONCILIATION_INCOMPLETE: ErrorSpec(409, retryable=False),
        ErrorCode.BILL_LINE_ASSIGNED: ErrorSpec(409, retryable=False),
        ErrorCode.SEPARATION_REQUIRED: ErrorSpec(409, retryable=False),
        ErrorCode.UNIT_MISMATCH: ErrorSpec(422, retryable=False),
        ErrorCode.CURRENCY_MISMATCH: ErrorSpec(422, retryable=False),
        ErrorCode.VALUE_OUT_OF_RANGE: ErrorSpec(422, retryable=False),
        ErrorCode.INVALID_VALUE: ErrorSpec(422, retryable=False),
    }
)

ENVELOPE_KEYS: Final = (
    "code",
    "message",
    "field_errors",
    "retryable",
    "request_id",
    "current_document_version",
    "suggested_next_action",
)


class ClinicError(Exception):
    """A business failure with a stable code; the message is plain text safe to show users.

    ``field_errors`` is keyed by stable line or field ID. Callers must not put salary values,
    SQL or exception text from lower layers into ``message``, ``field_errors`` or
    ``suggested_next_action``. Attributes are read-only after construction. (A frozen
    dataclass is not used because Python code such as contextlib assigns ``__traceback__``.)
    """

    __slots__ = ("_code", "_field_errors", "_message", "_suggested_next_action")

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        field_errors: Mapping[str, Sequence[str]] | None = None,
        suggested_next_action: str = "",
    ) -> None:
        if not isinstance(code, ErrorCode):
            raise TypeError("ClinicError.code must be an ErrorCode")
        if not message.strip():
            raise ValueError("ClinicError.message must be a non-empty plain message")
        frozen = {key: tuple(messages) for key, messages in (field_errors or {}).items()}
        super().__init__(code.value, message)
        self._code = code
        self._message = message
        self._field_errors: Mapping[str, tuple[str, ...]] = MappingProxyType(frozen)
        self._suggested_next_action = suggested_next_action

    @property
    def code(self) -> ErrorCode:
        return self._code

    @property
    def message(self) -> str:
        return self._message

    @property
    def field_errors(self) -> Mapping[str, tuple[str, ...]]:
        return self._field_errors

    @property
    def suggested_next_action(self) -> str:
        return self._suggested_next_action

    def __str__(self) -> str:
        return f"{self._code.value}: {self._message}"

    @property
    def http_status(self) -> int:
        return ERROR_SPECS[self.code].http_status

    @property
    def retryable(self) -> bool:
        return ERROR_SPECS[self.code].retryable

    def to_envelope(
        self, *, request_id: str, current_document_version: int | None = None
    ) -> dict[str, object]:
        """Build the contract envelope.

        Pass ``current_document_version`` only when the caller is authorized to see it.
        """
        return {
            "code": self.code.value,
            "message": self.message,
            "field_errors": {key: list(value) for key, value in self.field_errors.items()},
            "retryable": self.retryable,
            "request_id": request_id,
            "current_document_version": current_document_version,
            "suggested_next_action": self.suggested_next_action,
        }
