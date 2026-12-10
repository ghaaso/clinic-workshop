"""Entered quantities to exact base units for purchasing lines (T01).

A line is entered in a pack version of its item (10 tablets per strip) or in the item's base
unit when no pack is chosen. The server converts; a client-supplied total is never accepted, a
result that is not a whole number of the item's quantum is UNIT_PRECISION, and nothing is
rounded. No pack size is forced: any whole number of any pack the catalogue holds is accepted.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from clinic.catalogue.models import Item, UnitConversion
from clinic.shared.errors import ClinicError, ErrorCode
from clinic.shared.quantity import Quantity, convert_exactly, exact_decimal, to_stored_scale


@dataclass(frozen=True, slots=True)
class Converted:
    entered: Decimal
    base: Decimal
    unit_label: str
    numerator: int
    denominator: int


def convert(
    item: Item,
    conversion: UnitConversion | None,
    entered: object,
    *,
    field: str,
    allow_zero: bool = False,
) -> Converted:
    """``entered`` units of ``conversion`` (or of the base unit) as exact base units."""
    amount = to_stored_scale(exact_decimal(entered, what="Quantity"), what="Quantity")
    if amount < 0 or (amount == 0 and not allow_zero):
        raise ClinicError(
            ErrorCode.INVALID_VALUE,
            "Enter a quantity greater than zero." if not allow_zero else "Enter zero or more.",
            field_errors={field: ["Must be positive." if not allow_zero else "Zero or more."]},
        )
    if conversion is None:
        numerator, denominator, label = 1, 1, item.base_unit
    else:
        if conversion.item_id != item.pk:
            raise ClinicError(
                ErrorCode.INVALID_VALUE,
                "That pack belongs to another item.",
                field_errors={field: ["Choose a pack of this item."]},
            )
        numerator, denominator = conversion.numerator, conversion.denominator
        label = conversion.unit_label
    try:
        base = convert_exactly(amount, numerator, denominator, unit=item.base_unit)
        base = base.require_multiple_of(item.quantum)
    except ClinicError as error:
        raise ClinicError(
            error.code,
            error.message,
            field_errors={field: [f"Use whole steps of {_step(item)} {item.base_unit}."]},
        ) from None
    return Converted(amount, base.amount, label, numerator, denominator)


def _step(item: Item) -> str:
    return Quantity.of(item.quantum, item.base_unit).to_wire().rstrip("0").rstrip(".")


def show(quantity: Decimal, unit: str) -> str:
    """A quantity as people read it: no trailing zeros, the unit after it."""
    text = f"{quantity:f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return f"{text} {unit}"
