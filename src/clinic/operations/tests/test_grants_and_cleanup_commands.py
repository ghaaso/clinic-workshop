# ruff: noqa: E501 - the expected check texts and the SQL that breaks each guarantee read best on one line each
"""The two S11 management commands: grant verification and the documents cleanup entry point.

``verify_grants`` is run on the migrated test database as the runtime role (it must pass: the
migrations' own grants are what it checks), and its negative cases are made on the migrator
connection inside the test's transaction, which rolls back: a TEMPORARY grant (the restored-database
case, F-S11-2), a TRUNCATE grant, a function left executable by PUBLIC and a write grant on the
migration history. ``--production`` must fail here because the development migrator holds CREATEDB
(it creates the test databases): that is exactly the host check of F-S11-1.
"""

from __future__ import annotations

import io
import os
import re
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from django.conf import settings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connections

from clinic.identity.testing import Clock
from clinic.operations.management.commands.verify_grants import (
    OWNED_KINDS,
    check_bypass,
    check_parameter_grants,
    owned_objects,
    verify,
)

pytestmark = pytest.mark.django_db(databases=["default", "migrator"])


def _run(*args: str) -> str:
    out = io.StringIO()
    call_command("verify_grants", *args, stdout=out)
    return out.getvalue()


def _failures(**kwargs: Any) -> list[str]:
    runtime = str(settings.DATABASES["default"]["USER"])
    with connections["migrator"].cursor() as cursor:
        return [
            m
            for s, m in verify(cursor, runtime, production=kwargs.get("production", False))
            if s == "FAIL"
        ]


EXPECTED_PASSES = {
    "the database owner is not the runtime role",
    "owner O has no SUPERUSER, CREATEROLE, REPLICATION or BYPASSRLS",
    "runtime role R has no SUPERUSER, CREATEDB, CREATEROLE, REPLICATION or BYPASSRLS",
    "runtime role R is NOINHERIT and can log in",
    "no role membership involves R or O",
    "R can CONNECT to the database",
    "R has no TEMPORARY on the database",
    "R has no CREATE on the database",
    "PUBLIC has no TEMPORARY or CREATE on the database",
    "R has USAGE and no CREATE on schema public",
    "PUBLIC has no CREATE on schema public",
    "all N tables and views are owned by O",
    "R can read all N tables",
    "R holds no TRUNCATE, REFERENCES, TRIGGER or MAINTAIN on any table",
    "R cannot write through a view",
    "PUBLIC holds nothing on any table",
    "R cannot DELETE from an append-only table",
    "R cannot write the migration history",
    "R can only read the real-data authorization",
    "all N guard and check triggers in every non-system schema are enabled",
    "all N sequences: owner O, R USAGE and SELECT only, nothing for PUBLIC",
    "all N functions in every non-system schema: owner O, no SECURITY DEFINER, pinned search_path, no PUBLIC EXECUTE",
    "default privileges exist only for O",
    "no default privilege grants anything to PUBLIC",
    "default table privileges for O in public give R SELECT, INSERT, UPDATE and DELETE only",
    "default sequence privileges for O in public give R USAGE and SELECT only",
    "default function privileges for O revoke EXECUTE from PUBLIC",
    "R has no SET privilege on session_replication_role",
    "no role or database setting names session_replication_role",
    "session_replication_role is origin in this session",
    "no parameter privilege is granted to R or PUBLIC",
    "R has CREATE on no schema",
    "R owns none of these kinds of object in this database, nor any database: "
    + ", ".join(label for label, *_ in OWNED_KINDS),
    "R and PUBLIC hold no column-level grant in any schema ; has_table_privilege cannot see these",
}
# What `--production` adds (the two checks only a host can satisfy); GT-18: asserted, so a dropped one is noticed.
PRODUCTION_ONLY = {
    "owner O has no CREATEDB",
    "PUBLIC has no CONNECT on the database",
}


def _normalised(message: str) -> str:
    # the role names come from the settings, not from literals (GT-18)
    runtime = str(settings.DATABASES["default"]["USER"])
    owner = str(settings.DATABASES["migrator"]["USER"])
    message = message.replace(runtime, "R").replace(owner, "O")
    return " ".join(re.sub(r"\d+", "N", re.sub(r"\([^)]*\)", "", message)).split())


def _results() -> list[tuple[str, str]]:
    runtime = str(settings.DATABASES["default"]["USER"])
    with connections["migrator"].cursor() as cursor:
        return list(verify(cursor, runtime, production=False))


def test_every_check_passes_and_none_has_been_removed() -> None:
    """The exact set of passing checks: deleting a check from verify_grants changes this set."""
    passes = [_normalised(message) for status, message in _results() if status == "PASS"]
    assert len(passes) == len(set(passes))
    assert set(passes) == EXPECTED_PASSES
    assert [status for status, _ in _results() if status == "FAIL"] == []


def test_the_migrated_database_passes_every_grant_check() -> None:
    text = _run()
    assert "verify_grants: all checks passed" in text
    lines = text.splitlines()
    assert sum(line.startswith("PASS") for line in lines) == len(EXPECTED_PASSES)
    assert not any(line.startswith("FAIL") for line in lines)


def test_production_mode_adds_exactly_two_checks() -> None:
    """GT-18: `--production` runs every check of the plain run plus the two host-only ones, no more, no fewer."""
    runtime = str(settings.DATABASES["default"]["USER"])
    with connections["migrator"].cursor() as cursor:
        results = list(verify(cursor, runtime, production=True))
    verdicts = [_normalised(message) for status, message in results if status in ("PASS", "FAIL")]
    assert len(verdicts) == len(set(verdicts))
    assert set(verdicts) == EXPECTED_PASSES | PRODUCTION_ONLY
    assert len(EXPECTED_PASSES) + 2 == len(verdicts)


def test_production_mode_fails_while_the_migrator_can_create_databases() -> None:
    with pytest.raises(CommandError, match="check\\(s\\) failed"):
        _run("--production")
    failures = _failures(production=True)
    assert any("CREATEDB" in message for message in failures)


def test_a_restored_database_that_regrants_temporary_is_caught() -> None:
    runtime = settings.DATABASES["default"]["USER"]
    with connections["migrator"].cursor() as cursor:
        cursor.execute("SELECT current_database()")
        database = cursor.fetchone()[0]
        cursor.execute(f'GRANT TEMPORARY ON DATABASE "{database}" TO "{runtime}"')
    assert any("TEMPORARY" in message for message in _failures())


def test_truncate_on_a_table_or_write_on_the_migration_history_is_caught() -> None:
    runtime = settings.DATABASES["default"]["USER"]
    with connections["migrator"].cursor() as cursor:
        cursor.execute(f'GRANT TRUNCATE ON clinic_identity_user TO "{runtime}"')
        cursor.execute(f'GRANT INSERT ON django_migrations TO "{runtime}"')
    failures = _failures()
    assert any("TRUNCATE" in message for message in failures)
    assert any("migration history" in message for message in failures)


def test_a_function_executable_by_public_and_a_public_table_grant_are_caught() -> None:
    with connections["migrator"].cursor() as cursor:
        cursor.execute(
            "SELECT oid::regprocedure::text FROM pg_proc WHERE proname = 'clinic_refuse_change'"
        )
        signature = cursor.fetchone()[0]
        cursor.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO PUBLIC")
        cursor.execute("GRANT SELECT ON clinic_identity_user TO PUBLIC")
    failures = _failures()
    assert any("functions" in message for message in failures)
    assert any("PUBLIC holds nothing on any table" in message for message in failures)


def test_the_cleanup_command_reports_and_removes(
    settings: Any, scratch_dir: Path, frozen_clock: Clock
) -> None:
    root = scratch_dir
    settings.CLINIC_DOCUMENTS_ROOT = str(root)
    orphan = root / "ab" / ("ab" + "7" * 30)
    orphan.parent.mkdir()
    orphan.write_bytes(b"%PDF-1.7\n")
    old = (frozen_clock.now() - timedelta(days=3)).timestamp()
    os.utime(orphan, (old, old))
    out, err = io.StringIO(), io.StringIO()
    call_command("cleanup_documents", stdout=out, stderr=err)
    assert "removed 1 file(s); 0 problem(s)" in out.getvalue()
    assert not orphan.exists() and err.getvalue() == ""


def test_the_cleanup_command_exits_nonzero_when_the_root_is_a_link(
    settings: Any, scratch_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A link at the root: nothing is touched and the run fails visibly (F-S03-1). The link is
    simulated as a junction so the test means the same on every platform; real symlinks are tested
    in the documents tests where the platform allows them."""
    settings.CLINIC_DOCUMENTS_ROOT = str(scratch_dir)
    real_isjunction = os.path.isjunction
    monkeypatch.setattr(
        os.path, "isjunction", lambda path: Path(path) == scratch_dir or real_isjunction(path)
    )
    with pytest.raises(CommandError, match="finished with problems"):
        call_command("cleanup_documents", stdout=io.StringIO(), stderr=io.StringIO())


def test_a_disabled_guard_trigger_is_caught() -> None:
    """The reduced grants are half a guard: the trigger that refuses the change must be enabled."""
    with connections["migrator"].cursor() as cursor:
        cursor.execute(
            "SELECT c.relname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'public' AND NOT t.tgisinternal AND t.tgenabled = 'O' LIMIT 1"
        )
        table = cursor.fetchone()[0]
        cursor.execute(f'ALTER TABLE "{table}" DISABLE TRIGGER USER')
    failures = _failures()
    assert any("guard and check triggers" in message and table in message for message in failures)


def _fail_messages(*, runtime: str | None = None) -> str:
    name = runtime or str(settings.DATABASES["default"]["USER"])
    with connections["migrator"].cursor() as cursor:
        return "\n".join(m for s, m in verify(cursor, name, production=False) if s == "FAIL")


def test_create_on_a_schema_is_caught() -> None:
    runtime = settings.DATABASES["default"]["USER"]
    with connections["migrator"].cursor() as cursor:
        cursor.execute(f'GRANT CREATE ON SCHEMA public TO "{runtime}"')
    failures = _fail_messages()
    assert "CREATE on schema public" in failures and "CREATE on no schema" in failures


def test_update_on_a_sequence_is_caught() -> None:
    runtime = settings.DATABASES["default"]["USER"]
    with connections["migrator"].cursor() as cursor:
        cursor.execute(
            "SELECT relname FROM pg_class WHERE relkind = 'S' "
            "AND relnamespace = 'public'::regnamespace LIMIT 1"
        )
        sequence = cursor.fetchone()[0]
        cursor.execute(f'GRANT UPDATE ON SEQUENCE "{sequence}" TO "{runtime}"')
    assert "sequences" in _fail_messages()


def test_truncate_in_the_default_privileges_is_caught() -> None:
    runtime = settings.DATABASES["default"]["USER"]
    with connections["migrator"].cursor() as cursor:
        cursor.execute(
            f'ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT TRUNCATE ON TABLES TO "{runtime}"'
        )
    assert "default table privileges" in _fail_messages()


def test_a_column_level_grant_is_caught() -> None:
    runtime = settings.DATABASES["default"]["USER"]
    with connections["migrator"].cursor() as cursor:
        cursor.execute(f'GRANT UPDATE (id) ON django_migrations TO "{runtime}"')
    assert "column-level grant" in _fail_messages()


def test_role_membership_is_caught() -> None:
    # pg_monitor belongs to other roles: naming it as the runtime role tests membership
    failures = _fail_messages(runtime="pg_monitor")
    assert "no role membership involves" in failures


def test_a_runtime_role_that_is_the_owner_is_caught() -> None:
    owner = connections["migrator"].settings_dict["USER"]
    assert "is not the runtime role" in _fail_messages(runtime=str(owner))


# GT-18: every check has a negative that weakening it would fail. Each entry: the check (as in EXPECTED_PASSES), the SQL that
# breaks the guarantee (run on the migrator connection inside the test's transaction, which rolls back), and a fragment the
# FAIL line must contain; an optional fourth item names the role to verify instead of the runtime role.
NEGATIVES: list[tuple[str, tuple[str, ...], str, str | None]] = [
    (
        "R can CONNECT to the database",
        (
            'REVOKE CONNECT ON DATABASE "{db}" FROM PUBLIC',
            'REVOKE CONNECT ON DATABASE "{db}" FROM "{runtime}"',
        ),
        "can CONNECT to the database",
        None,
    ),
    (
        "R has no TEMPORARY on the database",
        ('GRANT TEMPORARY ON DATABASE "{db}" TO "{runtime}"',),
        "no TEMPORARY on the database",
        None,
    ),
    (
        "R has no CREATE on the database",
        ('GRANT CREATE ON DATABASE "{db}" TO "{runtime}"',),
        "no CREATE on the database",
        None,
    ),
    (
        "PUBLIC has no TEMPORARY or CREATE on the database",
        ('GRANT CREATE ON DATABASE "{db}" TO PUBLIC',),
        "PUBLIC has no TEMPORARY or CREATE on the database",
        None,
    ),
    (
        "R has USAGE and no CREATE on schema public",
        ('GRANT CREATE ON SCHEMA public TO "{runtime}"',),
        "USAGE and no CREATE on schema public",
        None,
    ),
    (
        "PUBLIC has no CREATE on schema public",
        ("GRANT CREATE ON SCHEMA public TO PUBLIC",),
        "PUBLIC has no CREATE on schema public",
        None,
    ),
    (
        "R has CREATE on no schema",
        ('GRANT CREATE ON SCHEMA public TO "{runtime}"',),
        "CREATE on no schema",
        None,
    ),
    (
        "R has CREATE on no schema",
        (
            "CREATE SCHEMA clinic_probe_schema",
            'GRANT CREATE ON SCHEMA clinic_probe_schema TO "{runtime}"',
        ),
        "CREATE on no schema",
        None,
    ),
    (
        "R can read all N tables",
        ('REVOKE SELECT ON clinic_identity_user FROM "{runtime}"',),
        "can read all",
        None,
    ),
    (
        "R holds no TRUNCATE, REFERENCES, TRIGGER or MAINTAIN on any table",
        ('GRANT TRUNCATE ON clinic_identity_user TO "{runtime}"',),
        "TRUNCATE, REFERENCES, TRIGGER or MAINTAIN",
        None,
    ),
    (
        "R holds no TRUNCATE, REFERENCES, TRIGGER or MAINTAIN on any table",
        ('GRANT REFERENCES ON clinic_identity_user TO "{runtime}"',),
        "TRUNCATE, REFERENCES, TRIGGER or MAINTAIN",
        None,
    ),
    (
        "R holds no TRUNCATE, REFERENCES, TRIGGER or MAINTAIN on any table",
        ('GRANT TRIGGER ON clinic_identity_user TO "{runtime}"',),
        "TRUNCATE, REFERENCES, TRIGGER or MAINTAIN",
        None,
    ),
    (
        "R holds no TRUNCATE, REFERENCES, TRIGGER or MAINTAIN on any table",
        ('GRANT MAINTAIN ON clinic_identity_user TO "{runtime}"',),
        "TRUNCATE, REFERENCES, TRIGGER or MAINTAIN",
        None,
    ),
    (
        "R cannot write through a view",
        (
            "CREATE VIEW clinic_probe_view AS SELECT 1 AS x",
            'GRANT SELECT, INSERT ON clinic_probe_view TO "{runtime}"',
        ),
        "write through a view",
        None,
    ),
    (
        "PUBLIC holds nothing on any table",
        ("GRANT SELECT ON clinic_identity_user TO PUBLIC",),
        "PUBLIC holds nothing on any table",
        None,
    ),
    (
        "PUBLIC holds nothing on any table",
        (
            "CREATE SCHEMA clinic_probe_schema",
            "CREATE TABLE clinic_probe_schema.t (a int)",
            "GRANT SELECT ON clinic_probe_schema.t TO PUBLIC",
        ),
        "PUBLIC holds nothing on any table",
        None,
    ),
    (
        "R cannot DELETE from an append-only table",
        ('GRANT DELETE ON "{append_only}" TO "{runtime}"',),
        "append-only",
        None,
    ),
    (
        "R cannot write the migration history",
        ('GRANT INSERT ON django_migrations TO "{runtime}"',),
        "migration history",
        None,
    ),
    (
        "R can only read the real-data authorization",
        ('GRANT INSERT ON clinic_operations_realdataauthorization TO "{runtime}"',),
        "real-data authorization",
        None,
    ),
    (
        "all N guard and check triggers in every non-system schema are enabled",
        ('ALTER TABLE "{guarded}" DISABLE TRIGGER USER',),
        "guard and check triggers",
        None,
    ),
    (
        "all N sequences: owner O, R USAGE and SELECT only, nothing for PUBLIC",
        ('GRANT UPDATE ON SEQUENCE "{sequence}" TO "{runtime}"',),
        "sequences",
        None,
    ),
    (
        "all N sequences: owner O, R USAGE and SELECT only, nothing for PUBLIC",
        ('GRANT SELECT ON SEQUENCE "{sequence}" TO PUBLIC',),
        "sequences",
        None,
    ),
    (
        "all N functions in every non-system schema: owner O, no SECURITY DEFINER, pinned search_path, no PUBLIC EXECUTE",
        ("GRANT EXECUTE ON FUNCTION {signature} TO PUBLIC",),
        "functions in every non-system schema",
        None,
    ),
    (
        "all N functions in every non-system schema: owner O, no SECURITY DEFINER, pinned search_path, no PUBLIC EXECUTE",
        ("ALTER FUNCTION {signature} SECURITY DEFINER",),
        "functions in every non-system schema",
        None,
    ),
    (
        "all N functions in every non-system schema: owner O, no SECURITY DEFINER, pinned search_path, no PUBLIC EXECUTE",
        ("ALTER FUNCTION {signature} RESET search_path",),
        "functions in every non-system schema",
        None,
    ),
    (
        "all N functions in every non-system schema: owner O, no SECURITY DEFINER, pinned search_path, no PUBLIC EXECUTE",
        (
            "CREATE SCHEMA clinic_probe_schema",
            "CREATE FUNCTION clinic_probe_schema.probe_fn() RETURNS int LANGUAGE sql AS 'select 1'",
        ),
        "clinic_probe_schema.probe_fn",
        None,
    ),
    (
        "no default privilege grants anything to PUBLIC",
        ("ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO PUBLIC",),
        "no default privilege grants anything to PUBLIC",
        None,
    ),
    (
        "default table privileges for O in public give R SELECT, INSERT, UPDATE and DELETE only",
        ('ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT TRUNCATE ON TABLES TO "{runtime}"',),
        "default table privileges",
        None,
    ),
    (
        "default table privileges for O in public give R SELECT, INSERT, UPDATE and DELETE only",
        ('ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT MAINTAIN ON TABLES TO "{runtime}"',),
        "default table privileges",
        None,
    ),
    (
        "default sequence privileges for O in public give R USAGE and SELECT only",
        ('ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT UPDATE ON SEQUENCES TO "{runtime}"',),
        "default sequence privileges",
        None,
    ),
    (
        "default function privileges for O revoke EXECUTE from PUBLIC",
        ("ALTER DEFAULT PRIVILEGES GRANT EXECUTE ON FUNCTIONS TO PUBLIC",),
        "default function privileges",
        None,
    ),
    (
        "R and PUBLIC hold no column-level grant in any schema ; has_table_privilege cannot see these",
        ('GRANT UPDATE (id) ON django_migrations TO "{runtime}"',),
        "column-level grant",
        None,
    ),
    (
        "R and PUBLIC hold no column-level grant in any schema ; has_table_privilege cannot see these",
        ("GRANT SELECT (id) ON django_migrations TO PUBLIC",),
        "column-level grant",
        None,
    ),
    (
        "R and PUBLIC hold no column-level grant in any schema ; has_table_privilege cannot see these",
        (
            "CREATE SCHEMA clinic_probe_schema",
            "CREATE TABLE clinic_probe_schema.t (a int)",
            'GRANT SELECT (a) ON clinic_probe_schema.t TO "{runtime}"',
        ),
        "column-level grant",
        None,
    ),
    ("no role membership involves R or O", (), "no role membership involves", "pg_monitor"),
    ("the database owner is not the runtime role", (), "is not the runtime role", "{owner}"),
]
# Checks that no migrator-level statement can break, with where they ARE broken and watched fail: the rig's grants-negatives
# drill (deploy/drills/n_grants_negatives.sh) runs each as the database superuser against a scratch database (GT-17).
NEEDS_SUPERUSER = {
    "owner O has no SUPERUSER, CREATEROLE, REPLICATION or BYPASSRLS": "ALTER ROLE ... CREATEROLE",
    "runtime role R has no SUPERUSER, CREATEDB, CREATEROLE, REPLICATION or BYPASSRLS": "ALTER ROLE ... SUPERUSER / CREATEROLE",
    "runtime role R is NOINHERIT and can log in": "ALTER ROLE ... INHERIT",
    "all N tables and views are owned by O": "ALTER TABLE ... OWNER TO another role",
    "default privileges exist only for O": "ALTER DEFAULT PRIVILEGES FOR ROLE another role",
}
# Checks proved elsewhere in this file against a scripted cursor or by their own test.
PROVED_BY_OTHER_TESTS = {
    "R has no SET privilege on session_replication_role": "test_ways_to_switch_the_guard_triggers_off_are_caught",
    "no role or database setting names session_replication_role": "test_ways_to_switch_the_guard_triggers_off_are_caught",
    "session_replication_role is origin in this session": "test_ways_to_switch_the_guard_triggers_off_are_caught",
    "no parameter privilege is granted to R or PUBLIC": "test_a_parameter_privilege_for_the_runtime_role_or_public_is_caught",
    "R owns none of these kinds of object in this database, nor any database: "
    + ", ".join(label for label, *_ in OWNED_KINDS): "test_every_kind_of_owned_object_is_found",
}


@pytest.fixture
def probe() -> dict[str, str]:
    """Names the negatives need, looked up on the migrated test database."""
    runtime = str(settings.DATABASES["default"]["USER"])
    owner = str(settings.DATABASES["migrator"]["USER"])
    with connections["migrator"].cursor() as cursor:
        cursor.execute("SELECT current_database()")
        database = cursor.fetchone()[0]
        cursor.execute(
            "SELECT c.relname FROM pg_trigger t JOIN pg_proc p ON p.oid = t.tgfoid JOIN pg_class c ON c.oid = t.tgrelid "
            "WHERE p.proname = 'clinic_refuse_change' AND NOT t.tgisinternal LIMIT 1"
        )
        append_only = cursor.fetchone()[0]
        cursor.execute(
            "SELECT c.relname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'public' AND NOT t.tgisinternal AND t.tgenabled = 'O' LIMIT 1"
        )
        guarded = cursor.fetchone()[0]
        cursor.execute(
            "SELECT relname FROM pg_class WHERE relkind = 'S' AND relnamespace = 'public'::regnamespace LIMIT 1"
        )
        sequence = cursor.fetchone()[0]
        cursor.execute(
            "SELECT oid::regprocedure::text FROM pg_proc WHERE proname = 'clinic_refuse_change' LIMIT 1"
        )
        signature = cursor.fetchone()[0]
    return {
        "runtime": runtime,
        "owner": owner,
        "db": database,
        "append_only": append_only,
        "guarded": guarded,
        "sequence": sequence,
        "signature": signature,
    }


@pytest.mark.parametrize(
    ("check", "statements", "fragment", "role"),
    NEGATIVES,
    ids=[f"{n[0][:48]}-{i}" for i, n in enumerate(NEGATIVES)],
)
def test_each_check_fails_when_its_guarantee_is_broken(
    probe: dict[str, str], check: str, statements: tuple[str, ...], fragment: str, role: str | None
) -> None:
    """GT-18: a weakened check (one that no longer notices the broken guarantee) fails here, not only a deleted one."""
    assert check in EXPECTED_PASSES
    with connections["migrator"].cursor() as cursor:
        for statement in statements:
            cursor.execute(statement.format(**probe))
    failures = _fail_messages(runtime=role.format(**probe) if role else None)
    assert fragment in failures, failures


def test_every_check_has_a_negative_or_a_stated_reason() -> None:
    covered = {n[0] for n in NEGATIVES} | set(NEEDS_SUPERUSER) | set(PROVED_BY_OTHER_TESTS)
    assert EXPECTED_PASSES - covered == set(), "checks without a negative"
    assert covered - EXPECTED_PASSES == set(), "negatives for checks that no longer exist"


# kind -> (statement that creates one, the name the sweep must report; None: counted before and after)
_OWNED_SETUP: dict[str, tuple[str, str | None]] = {
    "class": ("CREATE TABLE clinic_probe_owned (a int)", "clinic_probe_owned"),
    "function": (
        "CREATE FUNCTION clinic_probe_owned_fn() RETURNS int LANGUAGE sql AS 'select 1'",
        "clinic_probe_owned_fn",
    ),
    "schema": ("CREATE SCHEMA clinic_probe_owned_schema", "clinic_probe_owned_schema"),
    "type": ("CREATE TYPE clinic_probe_owned_type AS ENUM ('a')", "clinic_probe_owned_type"),
    "large object": ("SELECT lo_create(0)", None),
    "operator": (
        "CREATE FUNCTION clinic_probe_eq(int, int) RETURNS bool LANGUAGE sql AS 'select $1 = $2'; "
        "CREATE OPERATOR === (LEFTARG = int, RIGHTARG = int, FUNCTION = clinic_probe_eq)",
        "===",
    ),
    "collation": ('CREATE COLLATION clinic_probe_collation FROM "C"', "clinic_probe_collation"),
    "text search configuration": (
        "CREATE TEXT SEARCH CONFIGURATION clinic_probe_cfg (COPY = simple)",
        "clinic_probe_cfg",
    ),
    "text search dictionary": (
        "CREATE TEXT SEARCH DICTIONARY clinic_probe_dict (TEMPLATE = simple)",
        "clinic_probe_dict",
    ),
    "statistics object": (
        "CREATE STATISTICS clinic_probe_stat (dependencies) ON app, name FROM django_migrations",
        "clinic_probe_stat",
    ),
    "publication": (
        "CREATE PUBLICATION clinic_probe_pub FOR TABLE django_migrations",
        "clinic_probe_pub",
    ),
    "database": ("SELECT 1", None),  # the test database itself is owned by the migrator
}


@pytest.mark.parametrize("kind", sorted(_OWNED_SETUP))
def test_every_kind_of_owned_object_is_found(kind: str) -> None:
    """GT-15, GU-04: an object of each creatable kind, owned by a role, shows up in the ownership
    sweep under its own name (the migrator plays the role here: it owns them). The kinds that
    need a superuser to create (operator class and family, conversion, extension, event trigger,
    foreign data wrapper and server, language) are still queried on every run: a wrong catalog
    or column name would fail the positive run."""
    owner = str(settings.DATABASES["migrator"]["USER"])
    statement, name = _OWNED_SETUP[kind]
    with connections["migrator"].cursor() as cursor:
        before = [str(row[0]) for row in owned_objects(cursor, owner)]
        cursor.execute(statement)
        cursor.execute("SELECT current_database()")
        database = str(cursor.fetchone()[0])
        after = [str(row[0]) for row in owned_objects(cursor, owner)]
    expected = database if kind == "database" else name
    if expected is None:  # a large object has only an oid: one more of the kind than before
        assert sum(i.startswith(f"{kind} ") for i in after) > sum(
            i.startswith(f"{kind} ") for i in before
        )
    else:
        assert f"{kind} {expected}" in after, (kind, expected)
    assert {label for label, *_ in OWNED_KINDS} >= set(_OWNED_SETUP)


class _Tamper:
    """The real migrator cursor with chosen answers altered. The checks that no migrator-level
    statement can break (they need a superuser) are proved on the rig by drill n; here the same
    checks are shown to FAIL when the catalog answers as it would after the change (GU-04)."""

    def __init__(self, real: Any, changes: dict[str, Any]) -> None:
        self.real, self.changes, self.sql = real, changes, ""

    def execute(self, sql: str, params: Any = None) -> None:
        self.sql = sql
        self.real.execute(sql, params)

    def fetchall(self) -> list[tuple[Any, ...]]:
        rows = list(self.real.fetchall())
        for key, change in self.changes.items():
            if key in self.sql:
                rows = change(rows)
        return rows


def _set(index: int, value: Any) -> Any:
    def change(rows: list[tuple[Any, ...]]) -> list[tuple[Any, ...]]:
        first = list(rows[0])
        first[index] = value
        return [tuple(first), *rows[1:]]

    return change


_RUNTIME_ROLE_QUERY = (
    "rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls, rolinherit"
)
_OWNER_ROLE_QUERY = "JOIN pg_roles r ON r.oid = d.datdba"
_TAMPERED = [
    ("runtime superuser", {_RUNTIME_ROLE_QUERY: _set(0, True)}, "has no SUPERUSER, CREATEDB"),
    ("runtime inherits", {_RUNTIME_ROLE_QUERY: _set(5, True)}, "NOINHERIT"),
    ("owner may create roles", {_OWNER_ROLE_QUERY: _set(3, True)}, "has no SUPERUSER, CREATEROLE"),
    (
        "large object owned by the runtime role",
        {"pg_largeobject_metadata": lambda rows: [*rows, ("large object 99999",)]},
        "owns none of these kinds",
    ),
    (
        "a table owned by another role",
        {"pg_get_userbyid(c.relowner)": _set(2, "someone_else")},
        "are owned by",
    ),
    (
        "default privileges of another role",
        {"FROM pg_default_acl a": lambda rows: [*rows, ("someone_else", "r", "public", "")]},
        "default privileges exist only for",
    ),
]


@pytest.mark.parametrize(("label", "changes", "fragment"), _TAMPERED, ids=[t[0] for t in _TAMPERED])
def test_checks_that_need_a_superuser_fail_on_the_catalog_answer(
    label: str, changes: dict[str, Any], fragment: str
) -> None:
    runtime = str(settings.DATABASES["default"]["USER"])
    with connections["migrator"].cursor() as cursor:
        results = verify(_Tamper(cursor, changes), runtime, production=False)
    assert any(s == "FAIL" and fragment in m for s, m in results), (
        label,
        [m for s, m in results if s == "FAIL"],
    )


class _Script:
    """A cursor that answers by a substring of the SQL."""

    def __init__(self, answers: dict[str, list[tuple[Any, ...]]]) -> None:
        self.answers = answers
        self.rows: list[tuple[Any, ...]] = []

    def execute(self, sql: str, params: Any = None) -> None:
        for key, rows in self.answers.items():
            if key in sql:
                self.rows = rows
                return
        raise AssertionError(sql)

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self.rows


@pytest.mark.parametrize(
    ("granted", "version", "ok"),
    [
        ([], 170000, True),
        ([("fsync:SET",)], 170000, False),
        ([("log_statement:ALTER SYSTEM",)], 150000, False),
        ([("fsync:SET",)], 140000, True),
    ],
)
def test_a_parameter_privilege_for_the_runtime_role_or_public_is_caught(
    granted: list[tuple[Any, ...]], version: int, ok: bool
) -> None:
    results: list[bool] = []
    check_parameter_grants(
        _Script({"server_version_num": [(str(version),)], "pg_parameter_acl": granted}),
        "R",
        lambda passed, message: results.append(passed),
    )
    assert results == ([] if version < 150000 else [ok])


class _Scripted:
    """A cursor that answers the three session_replication_role queries from a script."""

    def __init__(self, *, can_set: bool, named: int, current: str) -> None:
        self.answers: dict[str, list[tuple[Any, ...]]] = {
            "has_parameter_privilege": [(can_set,)],
            "pg_db_role_setting": [(0, 0)] * named,
            "SHOW": [(current,)],
        }
        self.rows: list[tuple[Any, ...]] = []

    def execute(self, sql: str, params: Any = None) -> None:
        for key, rows in self.answers.items():
            if key in sql:
                self.rows = rows
                return
        raise AssertionError(sql)

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self.rows


@pytest.mark.parametrize(
    ("can_set", "named", "current", "expected"),
    [
        (True, 0, "origin", "SET privilege on session_replication_role"),
        (False, 1, "origin", "setting names session_replication_role"),
        (False, 0, "replica", "session_replication_role is origin"),
    ],
)
def test_ways_to_switch_the_guard_triggers_off_are_caught(
    can_set: bool, named: int, current: str, expected: str
) -> None:
    failed: list[str] = []

    def check(ok: bool, message: str) -> None:
        if not ok:
            failed.append(message)

    check_bypass(_Scripted(can_set=can_set, named=named, current=current), "R", check)
    assert any(expected in message for message in failed)
