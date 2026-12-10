"""Exact stock quantities in an item's base unit.

Owner: shared kernel. Rules (domain-and-data-model.md, "Quantity" and "Conversion"):
PostgreSQL numeric(20,6), exact Decimal in Python, decimal strings over HTTP; movements are
multiples of the item's quantum; conversions are positive integer ratios that must be exactly
representable at six decimals, never rounded. Quantities in different base units never combine.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Context, Decimal, Inexact, InvalidOperation, localcontext
from fractions import Fraction
from typing import Final

from clinic.shared.errors import ClinicError, ErrorCode

SCALE: Final = 6
PRECISION: Final = 20
# A quantity written as text is at most this long, and a Decimal's magnitude is bounded
# before any exact Fraction is built from it (a huge exponent would cost seconds of CPU).
MAX_TEXT_LENGTH: Final = 64
MAX_ADJUSTED: Final = 40
MAX_INT_BITS: Final = 200  # about 60 decimal digits
_STEP: Final = Decimal(1).scaleb(-SCALE)
# numeric(20,6) holds at most 14 integer digits.
_LIMIT: Final = Decimal(10) ** (PRECISION - SCALE)
# Wide enough that no operation on in-range values is rounded; Inexact is trapped anyway.
_CONTEXT: Final = Context(prec=60, traps=[InvalidOperation, Inexact])


def exact_decimal(value: object, *, what: str) -> Decimal:
    """Accept Decimal, int or a plain decimal string; refuse float, bool and non-finite values."""
    if isinstance(value, bool | float):
        raise ClinicError(
            ErrorCode.INVALID_VALUE, f"{what} must be an exact decimal, not {type(value).__name__}."
        )
    if isinstance(value, Decimal):
        number = value
    elif isinstance(value, int):
        if value.bit_length() > MAX_INT_BITS:
            raise ClinicError(ErrorCode.VALUE_OUT_OF_RANGE, f"{what} is outside the stored range.")
        number = Decimal(value)
    elif isinstance(value, str):
        if len(value) > MAX_TEXT_LENGTH:
            raise ClinicError(ErrorCode.INVALID_VALUE, f"{what} is too long to be a quantity.")
        if not _is_plain_decimal(value):
            raise ClinicError(ErrorCode.INVALID_VALUE, f"{what} must be a plain decimal string.")
        number = Decimal(value)
    else:
        raise ClinicError(ErrorCode.INVALID_VALUE, f"{what} must be an exact decimal.")
    if not number.is_finite():
        raise ClinicError(ErrorCode.INVALID_VALUE, f"{what} must be finite.")
    if len(number.as_tuple().digits) > MAX_TEXT_LENGTH:
        # A Decimal argument skips the text-length limit, and an exact Fraction of many digits
        # is quadratic to build; no quantity has this many significant digits.
        raise ClinicError(ErrorCode.INVALID_VALUE, f"{what} has too many digits to be a quantity.")
    if number != 0 and number.adjusted() > MAX_ADJUSTED:
        raise ClinicError(ErrorCode.VALUE_OUT_OF_RANGE, f"{what} is outside the stored range.")
    if number != 0 and number.adjusted() < -MAX_ADJUSTED:
        raise ClinicError(
            ErrorCode.UNIT_PRECISION, f"{what} cannot be represented in this item's stock unit."
        )
    return number


def _is_plain_decimal(text: str) -> bool:
    """Digits with an optional leading minus and one decimal point: no exponent, sign or spaces."""
    body = text.removeprefix("-")
    whole, _, fraction = body.partition(".")
    if not whole or not whole.isascii() or not whole.isdigit():
        return False
    return "." not in body or (bool(fraction) and fraction.isascii() and fraction.isdigit())


def to_stored_scale(number: Decimal, *, what: str) -> Decimal:
    """Return ``number`` at exactly six decimals, or raise if that would round or overflow."""
    if not number.is_finite():
        raise ClinicError(ErrorCode.INVALID_VALUE, f"{what} must be finite.")
    if abs(number) >= _LIMIT:
        raise ClinicError(ErrorCode.VALUE_OUT_OF_RANGE, f"{what} is outside the stored range.")
    with localcontext(_CONTEXT):
        try:
            scaled = number.quantize(_STEP)
        except Inexact:
            raise ClinicError(
                ErrorCode.UNIT_PRECISION,
                f"{what} cannot be represented in this item's stock unit.",
                suggested_next_action=f"Use at most {SCALE} decimal places.",
            ) from None
        # Adding zero turns a negative zero into zero so equal values share one wire form.
        return scaled + 0


def _invalid(message: str) -> ClinicError:
    return ClinicError(ErrorCode.INVALID_VALUE, message)


@dataclass(frozen=True, slots=True)
class Quantity:
    """An exact amount in one base unit, stored at six decimals.

    ``unit`` is the base unit code configured for the item (S01 owns the unit catalogue).
    Construct through :meth:`of`; arithmetic refuses mixed units, other operand types and
    out-of-range results. Every refusal is a ClinicError.
    """

    amount: Decimal
    unit: str

    def __post_init__(self) -> None:
        if not isinstance(self.amount, Decimal):
            raise _invalid("Quantity amount must be an exact decimal; use Quantity.of().")
        if not isinstance(self.unit, str) or not self.unit or self.unit != self.unit.strip():
            raise _invalid("Quantity unit must be a non-empty code.")
        object.__setattr__(self, "amount", to_stored_scale(self.amount, what="Quantity"))

    @classmethod
    def of(cls, value: object, unit: str) -> Quantity:
        return cls(exact_decimal(value, what="Quantity"), unit)

    @classmethod
    def zero(cls, unit: str) -> Quantity:
        return cls(Decimal(0), unit)

    def _same_unit(self, other: object) -> Quantity:
        if not isinstance(other, Quantity):
            raise _invalid("A quantity can only be combined with another quantity.")
        if self.unit != other.unit:
            raise ClinicError(
                ErrorCode.UNIT_MISMATCH,
                f"Cannot combine quantities in {self.unit} and {other.unit}.",
            )
        return other

    def __add__(self, other: object) -> Quantity:
        right = self._same_unit(other)
        with localcontext(_CONTEXT):
            return Quantity(self.amount + right.amount, self.unit)

    def __sub__(self, other: object) -> Quantity:
        right = self._same_unit(other)
        with localcontext(_CONTEXT):
            return Quantity(self.amount - right.amount, self.unit)

    def __neg__(self) -> Quantity:
        return Quantity(-self.amount, self.unit)

    @staticmethod
    def _step(quantum: object) -> Decimal:
        step = to_stored_scale(exact_decimal(quantum, what="Quantum"), what="Quantum")
        if step <= 0:
            raise _invalid("Quantum must be positive.")
        return step

    def is_multiple_of(self, quantum: object) -> bool:
        """True when this quantity is a whole number of ``quantum`` steps (quantum > 0)."""
        step = self._step(quantum)
        with localcontext(_CONTEXT):
            return self.amount % step == 0

    def require_multiple_of(self, quantum: object) -> Quantity:
        step = self._step(quantum)
        if not self.is_multiple_of(step):
            raise ClinicError(
                ErrorCode.UNIT_PRECISION,
                "Quantity cannot be represented in this item's stock unit.",
                suggested_next_action=f"Use a multiple of {step.normalize():f} {self.unit}.",
            )
        return self

    def to_wire(self) -> str:
        """Decimal string at the stored scale, for example ``"100.000000"``."""
        return f"{self.amount:f}"


def convert_exactly(entered: object, numerator: int, denominator: int, *, unit: str) -> Quantity:
    """Convert an entered quantity to base units by the ratio numerator/denominator.

    The product is computed as an exact fraction. A result outside numeric(20,6) is
    VALUE_OUT_OF_RANGE; one that would need rounding at six decimals (a ratio such as 1/3) is
    UNIT_PRECISION, never silently rounded into or out of stock.
    """
    for name, part in (("numerator", numerator), ("denominator", denominator)):
        if isinstance(part, bool) or not isinstance(part, int) or part <= 0:
            raise _invalid(f"Conversion {name} must be a positive integer.")
    amount = exact_decimal(entered, what="Entered quantity")
    base = Fraction(amount) * numerator / denominator
    if abs(base) >= _LIMIT:
        raise ClinicError(
            ErrorCode.VALUE_OUT_OF_RANGE, "Converted quantity is outside the stored range."
        )
    scaled = base * 10**SCALE
    if scaled.denominator != 1:
        raise ClinicError(
            ErrorCode.UNIT_PRECISION,
            "This conversion cannot be represented exactly in the stock unit.",
        )
    return Quantity(Decimal(scaled.numerator).scaleb(-SCALE), unit)
