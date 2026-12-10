from collections.abc import Callable

import pytest

from clinic.shared.errors import ClinicError, ErrorCode
from clinic.shared.money import Currency, Money, extend_line

LCU = Currency("LCU", 2)


def test_contract_payment_example_reduces_due_exactly_once() -> None:
    # contracts-and-permissions.md: 40000 paid against a 100000 invoice leaves 60000.
    due = Money.from_wire("100000", LCU) - Money.from_wire("40000", LCU)
    assert due.to_wire() == {"amount_minor": "60000", "currency": "LCU"}


@pytest.mark.parametrize("text", ["1.0", "01", "+1", " 1", "", "1e3", "-0x1"])
def test_wire_amount_must_be_a_plain_integer_string(text: str) -> None:
    with pytest.raises(ClinicError) as excinfo:
        Money.from_wire(text, LCU)
    assert excinfo.value.code is ErrorCode.INVALID_VALUE


@pytest.mark.parametrize("minor", [1.0, True, "1"])
def test_minor_units_must_be_int(minor: object) -> None:
    with pytest.raises(ClinicError):
        Money(minor, LCU)  # type: ignore[arg-type]


def test_bigint_range() -> None:
    assert Money(2**63 - 1, LCU).minor == 2**63 - 1
    with pytest.raises(ClinicError) as excinfo:
        Money(2**63, LCU)
    assert excinfo.value.code is ErrorCode.VALUE_OUT_OF_RANGE


def test_currencies_never_combine() -> None:
    with pytest.raises(ClinicError) as excinfo:
        _ = Money(1, LCU) + Money(1, Currency("PKR", 2))
    assert excinfo.value.code is ErrorCode.CURRENCY_MISMATCH
    # Same code with a different exponent is a configuration error, not the same currency.
    with pytest.raises(ClinicError):
        _ = Money(1, LCU) + Money(1, Currency("LCU", 0))


@pytest.mark.parametrize(
    ("code", "exponent"), [("lcu", 2), ("LC", 2), ("LCU", 5), ("LCU", -1), ("LCU", True)]
)
def test_currency_validation(code: str, exponent: int) -> None:
    with pytest.raises(ClinicError):
        Currency(code, exponent)


@pytest.mark.parametrize(
    ("price", "qty", "exponent", "expected"),
    [
        ("1.005", "1", 2, 101),  # ties go up in magnitude, not banker's rounding
        ("1.004999", "1", 2, 100),
        ("0.125", "3", 2, 38),  # 0.375 rounds once to 0.38
        ("-1.005", "1", 2, -101),  # half away from zero for negatives
        ("2.5", "1", 0, 3),
        ("12.345678", "100.5", 4, 12407406),  # exact product 1240.7406390
    ],
)
def test_line_extension_rounds_once_half_away_from_zero(
    price: str, qty: str, exponent: int, expected: int
) -> None:
    assert extend_line(price, qty, Currency("LCU", exponent)).minor == expected


def test_line_extension_refuses_float_inputs() -> None:
    with pytest.raises(ClinicError):
        extend_line(1.1, "1", LCU)


# G00-04: every kernel rejection is a ClinicError, never a TypeError or AttributeError.
@pytest.mark.parametrize(
    "build",
    [
        lambda: Money(1, LCU) + 1,
        lambda: Money(1, LCU) - "1",
        lambda: Money(1, "LCU"),  # type: ignore[arg-type]
        lambda: Money.zero("LCU"),  # type: ignore[arg-type]
        lambda: extend_line("1", "1", "LCU"),  # type: ignore[arg-type]
        lambda: Money.from_wire(100, LCU),  # type: ignore[arg-type]
    ],
)
def test_wrong_operand_types_are_invalid_value(build: Callable[[], object]) -> None:
    with pytest.raises(ClinicError) as excinfo:
        build()
    assert excinfo.value.code is ErrorCode.INVALID_VALUE


@pytest.mark.parametrize(
    ("price", "qty"),
    [("0.005", "1"), ("1.005", "1"), ("0.125", "3"), ("2.345", "7"), ("0.000001", "5000")],
)
def test_rounding_is_symmetric_so_a_reversal_nets_to_zero(price: str, qty: str) -> None:
    """D00-18: half away from zero, so the negated line is exactly the negated original."""
    line = extend_line(price, qty, LCU)
    reversal = extend_line(price, "-" + qty, LCU)
    assert reversal == -line
    assert (line + reversal).minor == 0
    assert extend_line("-" + price, qty, LCU) == reversal
