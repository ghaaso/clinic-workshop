"""TOTP against the RFC 6238 appendix B vectors (SHA-1), plus the replay and drift rules."""

import base64
from datetime import UTC, datetime

import pytest

from clinic.identity import totp

# RFC 6238 test key "12345678901234567890" as base32, and the published 8-digit codes.
RFC_SECRET = base64.b32encode(b"12345678901234567890").decode()
RFC_VECTORS = [
    (59, "94287082"),
    (1111111109, "07081804"),
    (1111111111, "14050471"),
    (1234567890, "89005924"),
    (2000000000, "69279037"),
    (20000000000, "65353130"),
]


@pytest.mark.parametrize(("seconds", "expected"), RFC_VECTORS)
def test_codes_match_the_rfc_vectors(seconds: int, expected: str) -> None:
    step = seconds // totp.STEP_SECONDS
    assert totp.code_for(RFC_SECRET, step, digits=8) == expected


def _at(seconds: int) -> datetime:
    return datetime.fromtimestamp(seconds, tz=UTC)


def test_six_digit_code_is_the_tail_of_the_eight_digit_one() -> None:
    assert totp.code_for(RFC_SECRET, 59 // 30) == "287082"


def test_a_code_is_accepted_once_and_not_replayed() -> None:
    moment = _at(1111111109)
    code = totp.code_for(RFC_SECRET, totp.step_at(moment))
    step = totp.verify(RFC_SECRET, code, moment, after_step=None)
    assert step == totp.step_at(moment)
    assert totp.verify(RFC_SECRET, code, moment, after_step=step) is None


def test_one_step_of_drift_is_accepted_two_are_not() -> None:
    moment = _at(1111111109)
    current = totp.step_at(moment)
    assert totp.verify(RFC_SECRET, totp.code_for(RFC_SECRET, current - 1), moment, after_step=None)
    assert totp.verify(RFC_SECRET, totp.code_for(RFC_SECRET, current + 1), moment, after_step=None)
    assert (
        totp.verify(RFC_SECRET, totp.code_for(RFC_SECRET, current - 2), moment, after_step=None)
        is None
    )


@pytest.mark.parametrize("bad", ["", "12345", "1234567", "abcdef", "12345a", "١٢٣٤٥٦"])
def test_malformed_codes_are_rejected(bad: str) -> None:
    assert totp.verify(RFC_SECRET, bad, _at(1111111109), after_step=None) is None


def test_spaces_in_a_typed_code_are_tolerated() -> None:
    moment = _at(1111111109)
    code = totp.code_for(RFC_SECRET, totp.step_at(moment))
    assert totp.verify(RFC_SECRET, f"{code[:3]} {code[3:]}", moment, after_step=None) is not None


def test_generated_secrets_are_distinct_base32() -> None:
    first, second = totp.generate_secret(), totp.generate_secret()
    assert first != second
    assert len(base64.b32decode(first)) == totp.SECRET_BYTES


def test_provisioning_uri_names_account_and_issuer() -> None:
    uri = totp.provisioning_uri("ABCDEFGH", "syn-owner", "Clinic")
    assert uri.startswith("otpauth://totp/Clinic%3Asyn-owner?secret=ABCDEFGH")
    assert "issuer=Clinic" in uri
