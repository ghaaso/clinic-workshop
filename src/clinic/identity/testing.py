"""Shared pytest fixtures: a settable clock and synthetic named accounts (loaded as a plugin
by src/conftest.py, so every module's tests can use them).

Accounts are invented (``syn-*`` usernames, "SYN ..." names). Passwords are test values for
these local databases only and are generated per test run, not stored in the repository.
"""

from __future__ import annotations

import secrets
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest
from django.test import Client

from clinic.identity import services, totp
from clinic.identity.models import User
from clinic.identity.permissions import Authority, effective_capabilities
from clinic.shared import clock

START = datetime(2026, 11, 3, 9, 0, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.current = START

    def now(self) -> datetime:
        return self.current

    def advance(self, **delta: float) -> datetime:
        self.current += timedelta(**delta)
        return self.current


@pytest.fixture
def frozen_clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    fake = Clock()
    monkeypatch.setattr(clock, "now", fake.now)
    return fake


@pytest.fixture
def password() -> str:
    return "SYN-" + secrets.token_urlsafe(16)


@pytest.fixture
def make_user(frozen_clock: Clock, password: str) -> Callable[..., User]:
    def build(name: str, **fields: object) -> User:
        return User.objects.create_user(f"syn-{name}", f"SYN {name.title()}", password, **fields)

    return build


@pytest.fixture
def authority_for(frozen_clock: Clock) -> Callable[..., Authority]:
    def build(user: User, *, mfa: bool = True) -> Authority:
        return Authority(user, mfa_verified=mfa, at=frozen_clock.now())

    return build


@pytest.fixture
def designated(frozen_clock: Clock) -> User:
    """The clinic's designated authority, created from the console as a new installation would."""
    user, _ = services.console_bootstrap(
        "syn-owner",
        "SYN Owner",
        ["user.manage", "grant.restricted"],
        reason="initial installation",
        at=frozen_clock.now(),
    )
    return user


@pytest.fixture
def second_admin(
    frozen_clock: Clock, designated: User, authority_for: Callable[..., Authority]
) -> User:
    """A second person who can manage access (ordinary grant by the first; user.manage is
    privileged so the first admin's grant is reviewed by the console path in this fixture)."""
    user, _ = services.console_bootstrap(
        "syn-admin2", "SYN Admin2", ["user.manage"], reason="second manager", at=frozen_clock.now()
    )
    return user


def enrol(user: User, at: datetime) -> list[str]:
    """Enrol a TOTP authenticator for ``user`` and return the recovery codes."""
    secret = services.begin_mfa_enrolment(user, mfa_verified=False, at=at)
    step_time = at
    codes = services.confirm_mfa_enrolment(
        user, totp.code_for(secret, totp.step_at(step_time)), at=at
    )
    return codes


def caps(user: User, at: datetime, *, mfa: bool = True) -> frozenset[str]:
    return effective_capabilities(user, mfa_verified=mfa, at=at)


def sign_in_client(user: User, password: str, clock: Clock | None = None) -> Client:
    """A test client signed in as ``user``, passing the second step if the account has one."""
    client = Client()
    response = client.post("/login/", {"username": user.username, "password": password})
    assert response.status_code == 302, response.content
    user.refresh_from_db()
    if user.mfa_enrolled:
        if clock is None:
            raise ValueError("An MFA account needs the test clock to pass its second step.")
        clock.advance(seconds=31)  # the enrolment code's step is used up
        code = totp.code_for(user.mfa_secret, totp.step_at(clock.now()))
        passed = client.post("/login/mfa/", {"code": code})
        assert passed.status_code == 302, passed.content
    return client
