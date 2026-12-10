"""Shared helpers for the development and test settings (never used by production)."""

from __future__ import annotations

import os

from django.core.exceptions import ImproperlyConfigured

from clinic.envfile import EnvFileError, load_env_file
from clinic.settings.base import BASE_DIR
from clinic.settings.environment import database_settings, read_database
from clinic.shared.money import SYNTHETIC_CURRENCY_CODE, Currency

# Development and tests read the untracked .env at the repository root; production never does.
try:
    load_env_file(BASE_DIR / ".env")
except EnvFileError as error:
    raise ImproperlyConfigured(str(error)) from None


def local_databases() -> dict[str, dict[str, object]]:
    """Database aliases from the environment, after the .env file has been applied."""
    problems: list[str] = []
    config = read_database(os.environ, problems, purpose="local")
    if problems:
        raise ImproperlyConfigured(
            "Local database settings are incomplete; copy .env.example to .env "
            "(docs/application/development-guide.md):\n- " + "\n- ".join(problems)
        )
    return database_settings(config)


# Synthetic values until Q-04 (currency/exponent) and the pilot timezone are confirmed.
SYNTHETIC_CURRENCY = Currency(SYNTHETIC_CURRENCY_CODE, 2)
SYNTHETIC_TIME_ZONE = "UTC"
