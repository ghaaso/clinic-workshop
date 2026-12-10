"""Shared fixtures for the UI tests: signed-in people who hold exactly the capabilities a test
names."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from django.test import Client

from clinic.identity import services as identity
from clinic.identity.capabilities import CAPABILITIES
from clinic.identity.testing import Clock, enrol, sign_in_client


@pytest.fixture
def person(frozen_clock: Clock, password: str) -> Callable[[str, list[str]], Client]:
    """A signed-in test client for a new synthetic person holding exactly these capabilities
    (privileged ones included: the console path reviews them, and the session passes MFA)."""

    def make(username: str, capabilities: list[str]) -> Client:
        user, _ = identity.console_bootstrap(
            username,
            username.upper(),
            capabilities,
            reason="synthetic UI test",
            at=frozen_clock.now(),
        )
        user.set_password(password)
        user.must_change_password = False
        user.save()
        enrol(user, frozen_clock.now())
        return sign_in_client(user, password, frozen_clock)

    return make


@pytest.fixture
def everything() -> list[str]:
    """Every capability but the infrastructure and recovery powers no screen needs."""
    return [name for name in CAPABILITIES if not name.startswith("system.")]
