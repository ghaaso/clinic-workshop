"""Reading and validating configuration from environment variables.

Production must fail closed (implementation-plan.md S00): if the secret key, allowed hosts,
database credentials, clinic timezone, currency or documents directory are absent,
placeholders, synthetic or unsafe values, importing the production settings raises
ImproperlyConfigured naming every problem, and nothing starts.

Two production purposes (S00 decision D00-16): the web process (``clinic.settings.production``)
holds only the runtime role's credentials and refuses to start if migrator credentials are in
its environment; the migration runner (``clinic.settings.production_migrate``) additionally
requires the migrator credentials and is the only production configuration with that alias.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from django.core.exceptions import ImproperlyConfigured

from clinic.shared.errors import ClinicError
from clinic.shared.money import Currency

Purpose = Literal["local", "web", "migrate"]

# Values that mark a template or a non-production key; production refuses them.
PLACEHOLDER_PREFIXES: Final = (
    "change-me",
    "dev-only-",
    "test-only-",
    "replace-",
    "django-insecure-",
)
MIN_SECRET_KEY_LENGTH: Final = 50
# A generated 50+ character key has far more. This refuses keys built from few distinct
# characters; it does not detect a longer repeated block, so a patterned key can pass.
MIN_SECRET_KEY_UNIQUE_CHARACTERS: Final = 16
# ISO 4217 codes starting with X are not national money (metals, funds, test) except these.
NATIONAL_X_CODES: Final = frozenset({"XAF", "XCD", "XCG", "XOF", "XPF"})
# Currency codes that are not a clinic's operating currency: synthetic, "no currency", testing,
# precious metals and fund or accounting units (ISO 4217 X-codes that are not national money).
REFUSED_CURRENCY_CODES: Final = frozenset(
    {"LCU", "XXX", "XTS", "XAU", "XAG", "XPT", "XPD", "XDR", "XBA", "XBB", "XBC", "XBD"}
)
# UTC and its aliases are the synthetic development zone; operational dates need the clinic's
# own zone (D00-17). Any Etc/* zone is refused for the same reason.
REFUSED_TIME_ZONES: Final = frozenset(
    {"UTC", "UCT", "GMT", "GMT0", "GMT+0", "GMT-0", "Greenwich", "Universal", "Zulu", "Factory"}
)
_ROLE_PATTERN: Final = re.compile(r"[a-z_][a-z0-9_]{0,62}")
# The deployed code tree (the directory holding src/ and manage.py), as settings/base.py has it.
CODE_ROOT: Final = Path(__file__).resolve().parents[3]

APP_REQUIRED: Final = (
    "DJANGO_SECRET_KEY",
    "DJANGO_ALLOWED_HOSTS",
    "CLINIC_TIME_ZONE",
    "CLINIC_CURRENCY_CODE",
    "CLINIC_CURRENCY_EXPONENT",
    "CLINIC_DOCUMENTS_ROOT",
)
RUNTIME_DB_REQUIRED: Final = (
    "CLINIC_DB_HOST",
    "CLINIC_DB_PORT",
    "CLINIC_DB_NAME",
    "CLINIC_DB_RUNTIME_USER",
    "CLINIC_DB_RUNTIME_PASSWORD",
)
MIGRATOR_DB_VARIABLES: Final = ("CLINIC_DB_MIGRATOR_USER", "CLINIC_DB_MIGRATOR_PASSWORD")

WEB_REQUIRED: Final = APP_REQUIRED + RUNTIME_DB_REQUIRED
MIGRATE_REQUIRED: Final = WEB_REQUIRED + MIGRATOR_DB_VARIABLES


@dataclass(frozen=True, slots=True)
class DatabaseConfig:
    host: str
    port: int
    name: str
    runtime_user: str
    runtime_password: str
    # Absent (None) in the production web process.
    migrator_user: str | None
    migrator_password: str | None


@dataclass(frozen=True, slots=True)
class ClinicConfig:
    secret_key: str
    allowed_hosts: tuple[str, ...]
    time_zone: str
    currency: Currency
    database: DatabaseConfig
    documents_root: str


def _is_placeholder(value: str) -> bool:
    return value.lower().startswith(PLACEHOLDER_PREFIXES)


def _ascii_int(text: str) -> int | None:
    """Parse plain ASCII digits; anything else (signs, superscripts, other scripts) is None."""
    return int(text) if text.isascii() and text.isdigit() else None


def _is_repeated_block(text: str) -> bool:
    """True if ``text`` is one shorter block repeated (abcdabcdabcd...)."""
    return len(text) > 1 and text in (text + text)[1:-1]


def _valid_time_zone(name: str) -> bool:
    if name not in available_timezones():
        return False
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return False
    return True


def read_database(
    env: Mapping[str, str], problems: list[str], *, purpose: Purpose
) -> DatabaseConfig:
    """Read the database settings for ``purpose``, appending a message for each problem.

    ``local`` and ``migrate`` require the migrator credentials; ``web`` forbids them.
    """
    values = {key: env.get(key, "").strip() for key in RUNTIME_DB_REQUIRED + MIGRATOR_DB_VARIABLES}
    for key in RUNTIME_DB_REQUIRED:
        if not values[key]:
            problems.append(f"{key} is not set")
    if purpose == "web":
        for key in MIGRATOR_DB_VARIABLES:
            if key in env:
                problems.append(
                    f"{key} must not be set for the web process; migrations use "
                    "clinic.settings.production_migrate"
                )
    else:
        for key in MIGRATOR_DB_VARIABLES:
            if not values[key]:
                problems.append(f"{key} is not set")

    port = 0
    if values["CLINIC_DB_PORT"]:
        parsed = _ascii_int(values["CLINIC_DB_PORT"])
        if parsed is not None and 0 < parsed < 65536:
            port = parsed
        else:
            problems.append("CLINIC_DB_PORT must be a TCP port number")

    roles = (
        ("CLINIC_DB_RUNTIME_USER",)
        if purpose == "web"
        else ("CLINIC_DB_RUNTIME_USER", "CLINIC_DB_MIGRATOR_USER")
    )
    for key in roles:
        if values[key] and not _ROLE_PATTERN.fullmatch(values[key]):
            problems.append(f"{key} must be a lower-case PostgreSQL role name")
    runtime, migrator = values["CLINIC_DB_RUNTIME_USER"], values["CLINIC_DB_MIGRATOR_USER"]
    if purpose != "web" and runtime and runtime == migrator:
        problems.append(
            "CLINIC_DB_RUNTIME_USER and CLINIC_DB_MIGRATOR_USER must be different roles"
        )

    with_migrator = purpose != "web"
    return DatabaseConfig(
        host=values["CLINIC_DB_HOST"],
        port=port,
        name=values["CLINIC_DB_NAME"],
        runtime_user=runtime,
        runtime_password=values["CLINIC_DB_RUNTIME_PASSWORD"],
        migrator_user=migrator if with_migrator else None,
        migrator_password=values["CLINIC_DB_MIGRATOR_PASSWORD"] if with_migrator else None,
    )


def _check_secret_key(secret_key: str, problems: list[str]) -> None:
    if not secret_key:
        problems.append("DJANGO_SECRET_KEY is not set")
    elif (
        _is_placeholder(secret_key)
        or len(secret_key) < MIN_SECRET_KEY_LENGTH
        or len(set(secret_key)) < MIN_SECRET_KEY_UNIQUE_CHARACTERS
        or _is_repeated_block(secret_key)
    ):
        problems.append(
            f"DJANGO_SECRET_KEY must be a generated secret of at least {MIN_SECRET_KEY_LENGTH} "
            f"characters with at least {MIN_SECRET_KEY_UNIQUE_CHARACTERS} different characters "
            "and no repeated block, "
            "not a template, development or django-insecure value"
        )


def _check_time_zone(time_zone: str, problems: list[str]) -> None:
    if not time_zone:
        problems.append("CLINIC_TIME_ZONE is not set")
    elif not _valid_time_zone(time_zone):
        problems.append("CLINIC_TIME_ZONE must be an IANA timezone name such as 'Asia/Karachi'")
    elif time_zone in REFUSED_TIME_ZONES or time_zone.startswith("Etc/"):
        problems.append(
            "CLINIC_TIME_ZONE must be the clinic's own zone such as 'Asia/Karachi', "
            "not UTC or an Etc/ zone (the synthetic development zone)"
        )


def _check_currency(code: str, exponent: str, problems: list[str]) -> Currency | None:
    if not code:
        problems.append("CLINIC_CURRENCY_CODE is not set")
    if not exponent:
        problems.append("CLINIC_CURRENCY_EXPONENT is not set")
    if not (code and exponent):
        return None
    parsed = _ascii_int(exponent)
    if parsed is None:
        problems.append("CLINIC_CURRENCY_EXPONENT must be an integer from 0 to 4")
        return None
    try:
        currency = Currency(code, parsed)
    except ClinicError as error:
        problems.append(f"CLINIC_CURRENCY_CODE/EXPONENT invalid: {error.message}")
        return None
    if currency.code in REFUSED_CURRENCY_CODES or (
        currency.code.startswith("X") and currency.code not in NATIONAL_X_CODES
    ):
        problems.append(
            f"CLINIC_CURRENCY_CODE {currency.code} is a synthetic, testing or no-currency code"
        )
        return None
    return currency


def documents_root_problem(
    value: str, *, production: bool, code_root: Path = CODE_ROOT
) -> str | None:
    """Why ``value`` cannot hold attachments, or None (S03 gate G03-03, G03-04).

    Always: an absolute path that is not the code tree or a directory containing it (a cleanup
    pass there could reach application files). Development may keep files under the code
    tree's ``var/`` only; production needs an existing, writable directory outside the tree.
    """
    name = "CLINIC_DOCUMENTS_ROOT"
    if not value:
        return f"{name} is not set"
    path = Path(value)
    if not path.is_absolute():
        return f"{name} must be an absolute path, not one relative to the working directory"
    root, code = Path(os.path.realpath(path)), Path(os.path.realpath(code_root))
    if code.is_relative_to(root):
        return f"{name} must be a directory for documents only, not the code tree or above it"
    if root.is_relative_to(code) and (production or not root.is_relative_to(code / "var")):
        return f"{name} must be a directory outside the application's code tree"
    if production and not root.is_dir():
        return f"{name} must be an existing directory"
    if production and not os.access(root, os.W_OK | os.X_OK):
        return f"{name} must be writable by the application"
    return None


def validate_production(
    env: Mapping[str, str], *, purpose: Literal["web", "migrate"]
) -> ClinicConfig:
    """Return the production configuration or raise ImproperlyConfigured listing every problem."""
    problems: list[str] = []

    def get(key: str) -> str:
        return env.get(key, "").strip()

    secret_key = get("DJANGO_SECRET_KEY")
    _check_secret_key(secret_key, problems)

    hosts = tuple(host.strip() for host in get("DJANGO_ALLOWED_HOSTS").split(",") if host.strip())
    if not hosts:
        problems.append("DJANGO_ALLOWED_HOSTS is not set")
    elif "*" in hosts:
        problems.append("DJANGO_ALLOWED_HOSTS must not contain '*'")

    time_zone = get("CLINIC_TIME_ZONE")
    _check_time_zone(time_zone, problems)
    currency = _check_currency(
        get("CLINIC_CURRENCY_CODE"), get("CLINIC_CURRENCY_EXPONENT"), problems
    )

    documents_root = get("CLINIC_DOCUMENTS_ROOT")
    if (problem := documents_root_problem(documents_root, production=True)) is not None:
        problems.append(problem)

    database = read_database(env, problems, purpose=purpose)
    for key in ("CLINIC_DB_RUNTIME_PASSWORD", "CLINIC_DB_MIGRATOR_PASSWORD"):
        value = get(key)
        if value and _is_placeholder(value):
            problems.append(f"{key} is a template value")

    if problems or currency is None:
        raise ImproperlyConfigured(
            f"Production settings ({purpose}) refused to start:\n- " + "\n- ".join(problems)
        )
    return ClinicConfig(
        secret_key=secret_key,
        allowed_hosts=hosts,
        time_zone=time_zone,
        currency=currency,
        database=database,
        documents_root=documents_root,
    )


def database_settings(db: DatabaseConfig) -> dict[str, dict[str, object]]:
    """``default`` uses the runtime role; ``migrator`` (schema owner) only when configured."""

    def alias(user: str, password: str) -> dict[str, object]:
        return {
            "ENGINE": "django.db.backends.postgresql",
            "HOST": db.host,
            "PORT": db.port,
            "NAME": db.name,
            "USER": user,
            "PASSWORD": password,
            "CONN_MAX_AGE": 0,
            "ATOMIC_REQUESTS": False,
            "OPTIONS": {"application_name": f"clinic:{user}"},
        }

    databases = {"default": alias(db.runtime_user, db.runtime_password)}
    if db.migrator_user is not None and db.migrator_password is not None:
        databases["migrator"] = alias(db.migrator_user, db.migrator_password)
    return databases
