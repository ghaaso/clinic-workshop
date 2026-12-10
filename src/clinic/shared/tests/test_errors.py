import contextlib

import pytest

from clinic.shared.errors import ENVELOPE_KEYS, ERROR_SPECS, ClinicError, ErrorCode


def test_every_code_has_a_spec_and_only_busy_is_retryable() -> None:
    assert set(ERROR_SPECS) == set(ErrorCode)
    assert {code for code, spec in ERROR_SPECS.items() if spec.retryable} == {
        ErrorCode.RETRYABLE_BUSY
    }


def test_envelope_shape() -> None:
    error = ClinicError(
        ErrorCode.RECEIPT_SPLIT,
        "Accepted plus rejected must equal delivered.",
        field_errors={"line-1": ["accepted_qty"]},
        suggested_next_action="Correct the line quantities.",
    )
    envelope = error.to_envelope(request_id="req-1")
    assert tuple(envelope) == ENVELOPE_KEYS
    assert envelope["code"] == "RECEIPT_SPLIT"
    assert envelope["retryable"] is False
    assert envelope["current_document_version"] is None
    assert envelope["field_errors"] == {"line-1": ["accepted_qty"]}
    assert error.http_status == 422


def test_field_errors_cannot_be_mutated_after_construction() -> None:
    source = {"line-1": ["first"]}
    error = ClinicError(ErrorCode.UNIT_PRECISION, "Bad quantity.", field_errors=source)
    source["line-1"].append("second")
    assert error.field_errors["line-1"] == ("first",)
    with pytest.raises(TypeError):
        error.field_errors["line-2"] = ("x",)  # type: ignore[index]


def test_construction_guards() -> None:
    with pytest.raises(TypeError):
        ClinicError("RECEIPT_SPLIT", "x")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="non-empty"):
        ClinicError(ErrorCode.RECEIPT_SPLIT, "  ")


def test_raises_through_contextlib_which_assigns_traceback() -> None:
    @contextlib.contextmanager
    def scope():  # type: ignore[no-untyped-def]
        yield

    with pytest.raises(ClinicError) as excinfo, scope():
        raise ClinicError(ErrorCode.FORBIDDEN, "You cannot perform this action.")
    assert str(excinfo.value) == "FORBIDDEN: You cannot perform this action."
