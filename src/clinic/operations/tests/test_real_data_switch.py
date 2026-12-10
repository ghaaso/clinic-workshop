"""The owner's real-data authorization (D11-18): off by default, never writable by the runtime
role (every web request), changed only by ``manage.py real_data`` through the migrator
connection, audited, readable afterwards, and revocable.

Everything here is synthetic or invented: the person named as authorizing ("Example Owner") and
the reasons are made up for the test. Tests that turn a scope on commit (``committed_db``),
because the runtime connection only sees a committed change; the fixture removes every row they
add afterwards.
"""

from __future__ import annotations

from io import StringIO
from pathlib import Path

import pytest
from django.conf import settings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import ProgrammingError, connection, connections, transaction

from clinic.identity.testing import Clock
from clinic.operations import realdata
from clinic.operations.models import AuditEvent, RealDataAuthorization
from clinic.shared.errors import ClinicError

TABLE = "clinic_operations_realdataauthorization"
SETTINGS_DIR = Path(__file__).resolve().parents[2] / "settings"
BY = "Example Owner"  # invented
SCOPES = (realdata.OPENING_IMPORTS, realdata.STAFF_RECORDS)


def _run(*args: str) -> str:
    out = StringIO()
    call_command("real_data", *args, stdout=out)
    return out.getvalue()


@pytest.mark.django_db
def test_both_scopes_are_off_on_a_freshly_migrated_database() -> None:
    assert not RealDataAuthorization.objects.exists()
    assert not any(realdata.allowed(scope) for scope in SCOPES)
    assert realdata.synthetic_everywhere()
    with connection.cursor() as cursor:
        for scope in SCOPES:
            cursor.execute("SELECT clinic_real_data_allowed(%s)", [scope])
            assert cursor.fetchone() == (False,)
    assert "off (never authorized)" in _run("status")


def test_no_settings_module_can_turn_real_data_on() -> None:
    """The state lives only in the database: no settings module (development, test, local or
    production) names it, so no environment variable or setting can turn it on."""
    for module in sorted(SETTINGS_DIR.glob("*.py")):
        text = module.read_text(encoding="utf-8").casefold()
        for word in ("real_data", "realdata", "real data"):
            assert word not in text, (module.name, word)


@pytest.mark.django_db
def test_the_runtime_role_can_read_the_authorization_and_nothing_more() -> None:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT has_table_privilege(current_user, %s, 'SELECT'), "
            "has_table_privilege(current_user, %s, 'INSERT'), "
            "has_table_privilege(current_user, %s, 'UPDATE'), "
            "has_table_privilege(current_user, %s, 'DELETE'), "
            "has_table_privilege(current_user, %s, 'TRUNCATE')",
            [TABLE] * 5,
        )
        assert cursor.fetchone() == (True, False, False, False, False)
    with pytest.raises(ProgrammingError, match="permission denied"), transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute(
                f"INSERT INTO {TABLE} (scope, state, at, authorized_by, reason, console_user) "  # noqa: S608
                "VALUES ('staff_records', 'on', now(), 'x', 'x', '')"
            )
    with pytest.raises(ProgrammingError, match="permission denied"), transaction.atomic():
        RealDataAuthorization.objects.create(
            scope="opening_imports", state="on", at="2026-11-10T00:00Z", authorized_by="x",
            reason="x",
        )  # fmt: skip
    assert not realdata.allowed(realdata.OPENING_IMPORTS)


@pytest.mark.django_db
def test_without_the_migrator_connection_nothing_can_be_changed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The web process has no migrator alias (D00-16): there the change is refused outright."""
    web_databases = {k: v for k, v in settings.DATABASES.items() if k != "migrator"}
    monkeypatch.setattr(settings, "DATABASES", web_databases)
    with pytest.raises(ClinicError, match="no migrator connection"):
        realdata.change(realdata.STAFF_RECORDS, on=True, authorized_by=BY, reason="invented")
    with pytest.raises(CommandError, match="no migrator connection"):
        _run("on", "staff-records", "--by", BY, "--reason", "invented")


@pytest.mark.django_db(databases=["default", "migrator"])
@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["on", "staff-records"], "--by"),
        (["on", "staff-records", "--by", BY], "--reason"),
        (["on", "staff-records", "--by", "  ", "--reason", "invented"], "--by"),
        (["on", "--by", BY, "--reason", "invented"], "Name the scope"),
        (["status", "staff-records"], "status takes no scope"),
    ],
)
def test_the_command_refuses_an_incomplete_instruction(args: list[str], message: str) -> None:
    with pytest.raises(CommandError, match=message):
        _run(*args)
    assert not RealDataAuthorization.objects.using("migrator").exists()
    assert not AuditEvent.objects.using("migrator").filter(action__startswith="operations.real")


@pytest.mark.django_db(databases=["default", "migrator"])
def test_an_unknown_scope_is_refused() -> None:
    with pytest.raises(CommandError):
        _run("on", "everything", "--by", BY, "--reason", "invented")


def test_on_records_who_when_and_why_with_an_audit_event_and_opens_one_scope_only(
    committed_db: None, frozen_clock: Clock
) -> None:
    printed = _run("on", "opening-imports", "--by", BY, "--reason", "Pilot opening (invented)")
    assert "Real data authorized in opening imports" in printed
    assert "The other scope is unchanged." in printed
    row = RealDataAuthorization.objects.get()
    assert (row.scope, row.state, row.authorized_by) == ("opening_imports", "on", BY)
    assert row.reason == "Pilot opening (invented)"
    assert row.at == frozen_clock.now()
    event = AuditEvent.objects.get(action="operations.real_data.on")
    assert event.reason == "Pilot opening (invented)"
    assert event.classification == "security"
    assert event.actor_id is None and event.actor_label == realdata.CONSOLE_ACTOR
    assert event.change["scope"] == "opening_imports"
    assert event.change["authorized_by"] == BY
    assert event.change["authorization"] == str(row.pk)
    # The runtime connection (the web's) sees it, in Python and in the database function.
    assert realdata.allowed(realdata.OPENING_IMPORTS)
    assert not realdata.allowed(realdata.STAFF_RECORDS)
    assert not realdata.synthetic_everywhere()
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT clinic_real_data_allowed('opening_imports'), "
            "clinic_real_data_allowed('staff_records')"
        )
        assert cursor.fetchone() == (True, False)
    status = _run("status")
    assert f"opening imports: on since {row.at.isoformat()}, by {BY}: Pilot" in status
    assert "staff and pay records: off (never authorized)" in status


def test_a_second_on_is_refused_and_off_restores_the_refusal_deleting_nothing(
    committed_db: None,
) -> None:
    _run("on", "staff-records", "--by", BY, "--reason", "invented pilot of pay")
    with pytest.raises(CommandError, match="already on"):
        _run("on", "staff-records", "--by", BY, "--reason", "invented again")
    printed = _run("off", "staff-records", "--by", BY, "--reason", "invented end of pilot")
    assert "Nothing stored was deleted or hidden" in printed
    assert not realdata.allowed(realdata.STAFF_RECORDS)
    assert realdata.synthetic_everywhere()
    with pytest.raises(CommandError, match="already off"):
        _run("off", "staff-records", "--by", BY, "--reason", "invented")
    states = list(RealDataAuthorization.objects.order_by("id").values_list("state", "reason"))
    assert states == [("on", "invented pilot of pay"), ("off", "invented end of pilot")]
    actions = AuditEvent.objects.filter(action__startswith="operations.real_data.")
    assert sorted(actions.values_list("action", flat=True)) == [
        "operations.real_data.off",
        "operations.real_data.on",
    ]


def test_the_authorization_history_cannot_be_rewritten_even_by_the_schema_owner(
    committed_db: None,
) -> None:
    row = realdata.change(realdata.STAFF_RECORDS, on=True, authorized_by=BY, reason="invented")
    migrator = connections[settings.MIGRATION_DATABASE_ALIAS]
    for statement in (
        f"UPDATE {TABLE} SET state = 'off' WHERE id = %s",  # noqa: S608
        f"DELETE FROM {TABLE} WHERE id = %s",  # noqa: S608
    ):
        with pytest.raises(Exception, match="append-only"):
            with transaction.atomic(using=migrator.alias), migrator.cursor() as cursor:
                cursor.execute(statement, [row.pk])
    assert realdata.allowed(realdata.STAFF_RECORDS)
