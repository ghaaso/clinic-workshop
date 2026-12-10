"""Production settings fail closed (S00 acceptance; gate findings G00-01 to G00-03).

No secrets, timezone or currency: no start. The web process never holds the migrator's
credentials or alias; only the migration runner's settings have them. manage.py never falls
back to development settings.
"""

import os
import secrets
import sys
import tempfile
from pathlib import Path

import pytest
from django.core.exceptions import ImproperlyConfigured

from clinic.devtools.spawn import run_child
from clinic.settings.environment import (
    MIGRATE_REQUIRED,
    MIGRATOR_DB_VARIABLES,
    WEB_REQUIRED,
    database_settings,
    validate_production,
)

REPO_ROOT = Path(__file__).resolve().parents[4]

# Generated per run: a production-shaped key that is never committed.
WEB = {
    "DJANGO_SECRET_KEY": secrets.token_urlsafe(50),
    "DJANGO_ALLOWED_HOSTS": "clinic.example.test",
    "CLINIC_TIME_ZONE": "Asia/Karachi",
    "CLINIC_CURRENCY_CODE": "PKR",
    "CLINIC_CURRENCY_EXPONENT": "2",
    # An existing, writable absolute directory outside the code tree.
    "CLINIC_DOCUMENTS_ROOT": tempfile.gettempdir(),
    "CLINIC_DB_HOST": "db",
    "CLINIC_DB_PORT": "5432",
    "CLINIC_DB_NAME": "clinic",
    "CLINIC_DB_RUNTIME_USER": "clinic_runtime",
    "CLINIC_DB_RUNTIME_PASSWORD": "synthetic-runtime-password",
}
MIGRATE = WEB | {
    "CLINIC_DB_MIGRATOR_USER": "clinic_migrator",
    "CLINIC_DB_MIGRATOR_PASSWORD": "synthetic-migrator-password",
}


def without(env: dict[str, str], key: str) -> dict[str, str]:
    return {k: v for k, v in env.items() if k != key}


def test_complete_web_environment_is_accepted_without_migrator_credentials() -> None:
    config = validate_production(WEB, purpose="web")
    assert config.time_zone == "Asia/Karachi"
    assert (config.currency.code, config.currency.exponent) == ("PKR", 2)
    assert config.database.migrator_user is None
    assert list(database_settings(config.database)) == ["default"]


def test_complete_migrate_environment_adds_the_migrator_alias() -> None:
    config = validate_production(MIGRATE, purpose="migrate")
    assert list(database_settings(config.database)) == ["default", "migrator"]


@pytest.mark.parametrize("key", MIGRATOR_DB_VARIABLES)
def test_web_process_refuses_migrator_credentials_in_its_environment(key: str) -> None:
    with pytest.raises(ImproperlyConfigured, match=f"{key} must not be set for the web process"):
        validate_production(WEB | {key: MIGRATE[key]}, purpose="web")


@pytest.mark.parametrize(("env", "purpose", "key"), [
    *[(WEB, "web", key) for key in WEB_REQUIRED],
    *[(MIGRATE, "migrate", key) for key in MIGRATE_REQUIRED],
])  # fmt: skip
def test_each_missing_value_refuses_to_start(env: dict[str, str], purpose: str, key: str) -> None:
    with pytest.raises(ImproperlyConfigured, match=key):
        validate_production(without(env, key), purpose=purpose)  # type: ignore[arg-type]


@pytest.mark.parametrize("key", WEB_REQUIRED)
def test_blank_value_counts_as_missing(key: str) -> None:
    with pytest.raises(ImproperlyConfigured, match=key):
        validate_production(WEB | {key: "   "}, purpose="web")


def test_every_problem_is_reported_at_once() -> None:
    with pytest.raises(ImproperlyConfigured) as excinfo:
        validate_production({}, purpose="migrate")
    for key in MIGRATE_REQUIRED:
        assert key in str(excinfo.value)


# Random parameter ids (secrets.token_urlsafe): xdist workers must collect identical ids.
@pytest.mark.serial
@pytest.mark.parametrize(
    ("key", "value", "fragment"),
    [
        (
            "DJANGO_SECRET_KEY",
            "dev-only-insecure-key-never-used-in-production",
            "DJANGO_SECRET_KEY",
        ),
        ("DJANGO_SECRET_KEY", "change-me", "DJANGO_SECRET_KEY"),
        ("DJANGO_SECRET_KEY", "short", "DJANGO_SECRET_KEY"),
        ("DJANGO_SECRET_KEY", "django-insecure-" + secrets.token_urlsafe(50), "django-insecure"),
        ("DJANGO_SECRET_KEY", "Django-Insecure-" + secrets.token_urlsafe(50), "django-insecure"),
        ("DJANGO_SECRET_KEY", "k" * 80, "different characters"),
        ("DJANGO_SECRET_KEY", "abcdefgh" * 10, "different characters"),
        ("DJANGO_ALLOWED_HOSTS", "*", "DJANGO_ALLOWED_HOSTS"),
        ("CLINIC_TIME_ZONE", "Pakistan Standard Time", "CLINIC_TIME_ZONE"),
        ("CLINIC_TIME_ZONE", "../etc/passwd", "CLINIC_TIME_ZONE"),
        ("CLINIC_TIME_ZONE", "UTC", "not UTC"),
        ("CLINIC_TIME_ZONE", "Etc/UTC", "not UTC"),
        ("CLINIC_TIME_ZONE", "Etc/GMT-5", "not UTC"),
        ("CLINIC_TIME_ZONE", "Zulu", "not UTC"),
        ("CLINIC_TIME_ZONE", "Factory", "not UTC"),
        ("CLINIC_CURRENCY_CODE", "LCU", "synthetic"),
        ("CLINIC_CURRENCY_CODE", "XXX", "no-currency"),
        ("CLINIC_CURRENCY_CODE", "XTS", "testing"),
        ("CLINIC_CURRENCY_CODE", "XAU", "synthetic, testing or no-currency"),
        ("CLINIC_CURRENCY_CODE", "XDR", "synthetic, testing or no-currency"),
        ("CLINIC_CURRENCY_CODE", "rs", "CLINIC_CURRENCY_CODE"),
        ("CLINIC_CURRENCY_EXPONENT", "two", "CLINIC_CURRENCY_EXPONENT"),
        ("CLINIC_CURRENCY_EXPONENT", "²", "CLINIC_CURRENCY_EXPONENT"),  # superscript two
        ("CLINIC_CURRENCY_EXPONENT", "٢", "CLINIC_CURRENCY_EXPONENT"),  # Arabic-Indic two
        ("CLINIC_CURRENCY_EXPONENT", "9", "CLINIC_CURRENCY"),
        ("CLINIC_DB_PORT", "postgres", "CLINIC_DB_PORT"),
        ("CLINIC_DB_PORT", "¹²", "CLINIC_DB_PORT"),
        ("CLINIC_DB_RUNTIME_USER", "Clinic Runtime", "CLINIC_DB_RUNTIME_USER"),
        ("CLINIC_DB_RUNTIME_PASSWORD", "change-me-runtime", "CLINIC_DB_RUNTIME_PASSWORD"),
        ("CLINIC_DOCUMENTS_ROOT", "var/documents", "absolute path"),
        ("CLINIC_DOCUMENTS_ROOT", str(REPO_ROOT), "not the code tree or above it"),
        ("CLINIC_DOCUMENTS_ROOT", str(REPO_ROOT.parent), "not the code tree or above it"),
        ("CLINIC_DOCUMENTS_ROOT", str(REPO_ROOT / "var" / "documents"), "outside the application"),
        (
            "CLINIC_DOCUMENTS_ROOT",
            str(REPO_ROOT / "no-such-directory-syn"),
            "outside the application",
        ),
        (
            "CLINIC_DOCUMENTS_ROOT",
            os.path.join(tempfile.gettempdir(), "no-such-directory-syn-g03"),
            "existing directory",
        ),
    ],
)
def test_placeholder_or_invalid_values_refuse_to_start(key: str, value: str, fragment: str) -> None:
    """Every rejection is ImproperlyConfigured, never a bare ValueError."""
    with pytest.raises(ImproperlyConfigured, match=fragment):
        validate_production(WEB | {key: value}, purpose="web")


def test_migrator_must_differ_from_runtime_role() -> None:
    env = MIGRATE | {"CLINIC_DB_MIGRATOR_USER": "clinic_runtime"}
    with pytest.raises(ImproperlyConfigured, match="different roles"):
        validate_production(env, purpose="migrate")


def _clean_environment(extra: dict[str, str]) -> dict[str, str]:
    """The current environment minus every clinic, Django, Python and PostgreSQL variable."""
    prefixes = ("CLINIC_", "DJANGO_", "POSTGRES", "PG", "PYTHON")
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(prefixes)}
    return env | extra


def _run_manage(args: list[str], extra: dict[str, str]) -> tuple[int, str]:
    result = run_child(
        [sys.executable, str(REPO_ROOT / "manage.py"), *args],
        cwd=REPO_ROOT,
        env=_clean_environment(extra),
        capture_output=True,
        timeout=120,
    )
    return result.returncode, result.stdout + result.stderr


ALIASES = "from django.db import connections; print(sorted(connections.settings))"


def test_manage_py_has_no_default_settings_module() -> None:
    """G00-01: without --settings or DJANGO_SETTINGS_MODULE, nothing runs, not even dev."""
    code, output = _run_manage(["check"], {})
    assert code == 2
    assert "choose the settings explicitly" in output


def test_real_process_refuses_to_start_without_configuration() -> None:
    """A fresh production process with no variables exits non-zero, through either way of
    choosing the settings. The repository's .env holds development values; production must
    not read it."""
    for args, extra in (
        (["check", "--settings=clinic.settings.production"], {}),
        (["check"], {"DJANGO_SETTINGS_MODULE": "clinic.settings.production"}),
        (["check"], {"DJANGO_SETTINGS_MODULE": "clinic.settings.production_migrate"}),
    ):
        code, output = _run_manage(args, extra)
        assert code != 0, output
        assert "refused to start" in output
        for key in ("DJANGO_SECRET_KEY", "CLINIC_TIME_ZONE", "CLINIC_CURRENCY_CODE"):
            assert key in output


def test_web_process_passes_deploy_checks_and_has_no_migrator_alias() -> None:
    """G00-02: the running web configuration has only the runtime alias."""
    web = WEB | {"DJANGO_SETTINGS_MODULE": "clinic.settings.production"}
    code, output = _run_manage(["check", "--deploy", "--fail-level", "WARNING"], web)
    assert code == 0, output
    code, output = _run_manage(["shell", "-c", ALIASES], web)
    assert code == 0, output
    assert output.strip().splitlines()[-1] == "['default']"


def test_web_process_cannot_be_started_with_migrator_credentials() -> None:
    env = MIGRATE | {"DJANGO_SETTINGS_MODULE": "clinic.settings.production"}
    code, output = _run_manage(["check"], env)
    assert code != 0
    assert "must not be set for the web process" in output


def test_migration_runner_settings_have_the_migrator_alias() -> None:
    env = MIGRATE | {"DJANGO_SETTINGS_MODULE": "clinic.settings.production_migrate"}
    code, output = _run_manage(["shell", "-c", ALIASES], env)
    assert code == 0, output
    assert output.strip().splitlines()[-1] == "['default', 'migrator']"


def test_wsgi_entry_point_defaults_to_the_web_settings() -> None:
    text = (REPO_ROOT / "src/clinic/wsgi.py").read_text(encoding="utf-8")
    assert '"DJANGO_SETTINGS_MODULE", "clinic.settings.production"' in text
