from collections.abc import Callable
from decimal import Decimal

import pytest

from clinic.shared.errors import ClinicError, ErrorCode
from clinic.shared.quantity import Quantity, convert_exactly


def code_of(excinfo: pytest.ExceptionInfo[ClinicError]) -> ErrorCode:
    return excinfo.value.code


def test_wire_form_is_six_decimals_and_canonical() -> None:
    assert Quantity.of("100", "tablet").to_wire() == "100.000000"
    assert Quantity.of("-0", "tablet").to_wire() == "0.000000"
    assert Quantity.of("2.5", "ml") == Quantity.of(Decimal("2.500000"), "ml")


@pytest.mark.parametrize(
    "value",
    [1.5, True, "1e3", "+1", " 1", "1_000", "", ".5", "5.", "NaN", "Infinity", "١"],  # noqa: RUF001
)
def test_inexact_or_ambiguous_inputs_are_refused(value: object) -> None:
    with pytest.raises(ClinicError) as excinfo:
        Quantity.of(value, "tablet")
    assert code_of(excinfo) is ErrorCode.INVALID_VALUE


def test_more_than_six_decimals_is_unit_precision_not_rounding() -> None:
    with pytest.raises(ClinicError) as excinfo:
        Quantity.of("0.0000001", "ml")
    assert code_of(excinfo) is ErrorCode.UNIT_PRECISION


def test_numeric_20_6_range_is_enforced() -> None:
    assert Quantity.of("99999999999999.999999", "ml").to_wire() == "99999999999999.999999"
    with pytest.raises(ClinicError) as excinfo:
        Quantity.of("100000000000000", "ml")
    assert code_of(excinfo) is ErrorCode.VALUE_OUT_OF_RANGE


def test_arithmetic_is_exact_and_unit_checked() -> None:
    book = Quantity.of("75", "tablet")
    assert (book - Quantity.of("3", "tablet") - Quantity.of("2", "tablet")) == Quantity.of(
        "70", "tablet"
    )
    with pytest.raises(ClinicError) as excinfo:
        _ = book + Quantity.of("1", "ml")
    assert code_of(excinfo) is ErrorCode.UNIT_MISMATCH


def test_quantum_multiples() -> None:
    assert Quantity.of("10", "tablet").is_multiple_of(Decimal(1))
    assert Quantity.of("2.5", "ml").is_multiple_of(Decimal("0.5"))
    with pytest.raises(ClinicError) as excinfo:
        Quantity.of("0.5", "tablet").require_multiple_of(Decimal(1))
    assert code_of(excinfo) is ErrorCode.UNIT_PRECISION


def test_conversion_ten_packs_of_ten_is_exactly_one_hundred() -> None:
    # S01 example: 1 pack = 10 units yields exactly 100 for 10 packs.
    assert convert_exactly("10", 10, 1, unit="tablet").to_wire() == "100.000000"
    assert convert_exactly("1", 1, 8, unit="ml").to_wire() == "0.125000"


def test_non_representable_ratio_is_refused() -> None:
    with pytest.raises(ClinicError) as excinfo:
        convert_exactly("1", 1, 3, unit="ml")
    assert code_of(excinfo) is ErrorCode.UNIT_PRECISION


@pytest.mark.parametrize(("numerator", "denominator"), [(0, 1), (1, 0), (-1, 1), (True, 1)])
def test_conversion_ratio_must_be_positive_integers(numerator: int, denominator: int) -> None:
    with pytest.raises(ClinicError) as excinfo:
        convert_exactly("1", numerator, denominator, unit="ml")
    assert code_of(excinfo) is ErrorCode.INVALID_VALUE


# G00-04: every kernel rejection is a ClinicError with the contract's code, never a TypeError.
@pytest.mark.parametrize(
    "build",
    [
        lambda: Quantity.of("1", 5),  # type: ignore[arg-type]
        lambda: Quantity.of("1", ""),
        lambda: Quantity.of("1", " ml"),
        lambda: Quantity(1, "ml"),  # type: ignore[arg-type]
        lambda: Quantity.of("1", "ml") + 1,
        lambda: Quantity.of("1", "ml") - "1",
        lambda: Quantity.of("1", "ml").is_multiple_of(0.5),
        lambda: Quantity.of("1", "ml").require_multiple_of("0"),
    ],
)
def test_wrong_operand_types_are_invalid_value(build: Callable[[], object]) -> None:
    with pytest.raises(ClinicError) as excinfo:
        build()
    assert code_of(excinfo) is ErrorCode.INVALID_VALUE


def test_quantum_may_be_given_as_a_decimal_string() -> None:
    assert Quantity.of("0.6", "ml").require_multiple_of("0.3").to_wire() == "0.600000"
    with pytest.raises(ClinicError) as excinfo:
        Quantity.of("1", "ml").require_multiple_of("0.3")
    assert code_of(excinfo) is ErrorCode.UNIT_PRECISION
    assert "0.3 ml" in str(excinfo.value.suggested_next_action)


@pytest.mark.parametrize(
    ("entered", "numerator", "denominator"),
    [("99999999999999", 10, 1), ("10000000000000", 10, 1), ("-99999999999999", 10, 1)],
)
def test_conversion_overflow_is_value_out_of_range(
    entered: str, numerator: int, denominator: int
) -> None:
    with pytest.raises(ClinicError) as excinfo:
        convert_exactly(entered, numerator, denominator, unit="ml")
    assert code_of(excinfo) is ErrorCode.VALUE_OUT_OF_RANGE


def test_conversion_of_a_fine_quantity_by_a_large_ratio_stays_exact() -> None:
    assert convert_exactly("0.000001", 1000, 1, unit="ml").to_wire() == "0.001000"
    assert convert_exactly("0.000008", 1, 8, unit="ml").to_wire() == "0.000001"
    with pytest.raises(ClinicError) as excinfo:
        convert_exactly("0.000001", 1, 2, unit="ml")
    assert code_of(excinfo) is ErrorCode.UNIT_PRECISION


@pytest.mark.parametrize(
    ("value", "code"),
    [
        ("99999999999999.9999999", ErrorCode.UNIT_PRECISION),
        ("0.0000001", ErrorCode.UNIT_PRECISION),
        ("100000000000000", ErrorCode.VALUE_OUT_OF_RANGE),
        ("-100000000000000", ErrorCode.VALUE_OUT_OF_RANGE),
    ],
)
def test_too_precise_and_out_of_range_values_get_their_own_codes(
    value: str, code: ErrorCode
) -> None:
    # G00-14: a value that is merely too precise is UNIT_PRECISION, never VALUE_OUT_OF_RANGE.
    with pytest.raises(ClinicError) as excinfo:
        Quantity.of(value, "tablet")
    assert excinfo.value.code is code
