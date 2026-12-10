"""Money as signed integer minor units of one configured currency.

Owner: shared kernel. Rules (domain-and-data-model.md, "Money" and "Prices"): signed bigint
minor units with a currency code, no floating point, one configured currency and exponent
before financial posting (Q-04 open; "LCU" with exponent 2 is the synthetic test currency),
no implicit FX. Line extensions are computed exactly and rounded once to the currency
exponent, half away from zero (Python's ROUND_HALF_UP; S00 decision D00-18): 0.005 rounds to
0.01 and -0.005 to -0.01, so a reversed line is the exact negation of the original and the
pair nets to zero. Q-04's "half-up" is read this way until the finance reviewer decides.
Allocation and document rounding rules belong to S02 posting code. Every refusal is a
ClinicError.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Context, Decimal, Inexact, InvalidOperation, localcontext
from typing import Final

from clinic.shared.errors import ClinicError, ErrorCode
from clinic.shared.quantity import exact_decimal, to_stored_scale

SYNTHETIC_CURRENCY_CODE: Final = "LCU"
MAX_EXPONENT: Final = 4
_BIGINT_MIN: Final = -(2**63)
_BIGINT_MAX: Final = 2**63 - 1
_CODE_PATTERN: Final = re.compile(r"[A-Z]{3}")
_MINOR_PATTERN: Final = re.compile(r"-?(0|[1-9][0-9]*)")
_CONTEXT: Final = Context(prec=80, traps=[InvalidOperation, Inexact])


@dataclass(frozen=True, slots=True)
class Currency:
    """A currency code (three capital letters) and its minor-unit exponent (0 to 4)."""

    code: str
    exponent: int

    def __post_init__(self) -> None:
        if not isinstance(self.code, str) or not _CODE_PATTERN.fullmatch(self.code):
            raise ClinicError(
                ErrorCode.INVALID_VALUE, "Currency code must be three capital letters."
            )
        if (
            isinstance(self.exponent, bool)
            or not isinstance(self.exponent, int)
            or not 0 <= self.exponent <= MAX_EXPONENT
        ):
            raise ClinicError(
                ErrorCode.INVALID_VALUE,
                f"Currency exponent must be an integer from 0 to {MAX_EXPONENT}.",
            )

    @property
    def is_synthetic(self) -> bool:
        return self.code == SYNTHETIC_CURRENCY_CODE


@dataclass(frozen=True, slots=True)
class Money:
    """An exact signed amount in minor units of ``currency`` (fits PostgreSQL bigint)."""

    minor: int
    currency: Currency

    def __post_init__(self) -> None:
        if isinstance(self.minor, bool) or not isinstance(self.minor, int):
            raise ClinicError(
                ErrorCode.INVALID_VALUE, "Money must be an integer number of minor units."
            )
        if not _BIGINT_MIN <= self.minor <= _BIGINT_MAX:
            raise ClinicError(ErrorCode.VALUE_OUT_OF_RANGE, "Amount is outside the stored range.")
        if not isinstance(self.currency, Currency):
            raise ClinicError(ErrorCode.INVALID_VALUE, "Money needs a configured Currency.")

    @classmethod
    def zero(cls, currency: Currency) -> Money:
        return cls(0, currency)

    @classmethod
    def from_wire(cls, amount_minor: str, currency: Currency) -> Money:
        """Parse the contract's integer string, for example ``"40000"``."""
        if not isinstance(amount_minor, str) or not _MINOR_PATTERN.fullmatch(amount_minor):
            raise ClinicError(ErrorCode.INVALID_VALUE, "amount_minor must be an integer string.")
        return cls(int(amount_minor), currency)

    def _same_currency(self, other: object) -> Money:
        if not isinstance(other, Money):
            raise ClinicError(
                ErrorCode.INVALID_VALUE, "An amount can only be combined with another amount."
            )
        if self.currency != other.currency:
            raise ClinicError(
                ErrorCode.CURRENCY_MISMATCH,
                f"Cannot combine {self.currency.code} and {other.currency.code} amounts.",
            )
        return other

    def __add__(self, other: object) -> Money:
        right = self._same_currency(other)
        return Money(self.minor + right.minor, self.currency)

    def __sub__(self, other: object) -> Money:
        right = self._same_currency(other)
        return Money(self.minor - right.minor, self.currency)

    def __neg__(self) -> Money:
        return Money(-self.minor, self.currency)

    def to_wire(self) -> dict[str, str]:
        return {"amount_minor": str(self.minor), "currency": self.currency.code}


def extend_line(unit_price: object, quantity: object, currency: Currency) -> Money:
    """Exact ``unit_price * quantity`` (price in major units, numeric(20,6)), rounded once.

    The product is computed exactly and rounded once, half away from zero, to the currency
    exponent; callers sum rounded lines and never re-round a total.
    """
    if not isinstance(currency, Currency):
        raise ClinicError(ErrorCode.INVALID_VALUE, "A line extension needs a configured Currency.")
    price = to_stored_scale(exact_decimal(unit_price, what="Unit price"), what="Unit price")
    qty = to_stored_scale(exact_decimal(quantity, what="Quantity"), what="Quantity")
    with localcontext(_CONTEXT):
        # Exact: Inexact is trapped, and the precision covers any in-range product.
        product = price * qty * (Decimal(10) ** currency.exponent)
    # The single intended rounding step, outside the Inexact trap.
    with localcontext(Context(prec=80, traps=[InvalidOperation])):
        minor = product.quantize(Decimal(1), rounding=ROUND_HALF_UP)
    return Money(int(minor), currency)
