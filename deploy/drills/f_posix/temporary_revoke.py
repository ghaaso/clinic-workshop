"""Drill (f), check 3 helper (G02-19): run the REAL ``restrict`` function of operations migration 0002
against a SCRATCH database, as a role chosen by the host script.

    clinic-python /opt/clinic-rig/deploy/drills/f_posix/temporary_revoke.py \
        <database> <migrator-role> <runtime-role> <password>

The host script creates the scratch database and roles as the PostgreSQL superuser (the database is
owned by ``postgres`` or by the scratch migrator, depending on the scenario) and drops them afterwards.
This script imports ``clinic.operations.migrations.0002_function_and_default_privileges``, connects as
the scratch migrator over TCP with the scratch password, patches ONLY the in-memory setting that names
the runtime role (so ``_roles`` sees the scratch runtime role), and calls ``restrict(apps, editor)`` with
a minimal stand-in for Django's schema editor (``.connection.cursor()`` and ``.connection.ops.quote_name``).
On success it commits (the scratch database is dropped later); on an exception it rolls back, exactly
as Django's atomic migration would. It touches nothing in the ``clinic`` database.

Output: server notices (the WARNING a non-owner REVOKE produces), then ``RESULT:outcome=ok`` or
``RESULT:outcome=raised`` with the exception text.
"""

from __future__ import annotations

import importlib
import os
import sys
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _drill as d

d.bootstrap_django()

import psycopg  # noqa: E402
from django.conf import settings  # noqa: E402


class _Ops:
    @staticmethod
    def quote_name(name: str) -> str:
        return '"' + name.replace('"', '""') + '"'


class _Connection:
    def __init__(self, raw: psycopg.Connection) -> None:
        self._raw = raw
        self.ops = _Ops()

    def cursor(self):
        return self._raw.cursor()


class _Editor:
    def __init__(self, raw: psycopg.Connection) -> None:
        self.connection = _Connection(raw)


def connect(database: str, user: str, password: str) -> psycopg.Connection:
    configured = settings.DATABASES["default"]
    hosts = []
    for candidate in (configured.get("HOST"), "127.0.0.1"):
        if candidate and not str(candidate).startswith("/") and candidate not in hosts:
            hosts.append(candidate)
    port = configured.get("PORT") or 5432
    last: Exception | None = None
    for host in hosts:
        try:
            return psycopg.connect(
                host=host,
                port=port,
                dbname=database,
                user=user,
                password=password,
                connect_timeout=5,
            )
        except psycopg.Error as error:
            last = error
    d.say(f"RESULT:outcome=cannot-connect ({last})")
    d.finish(4)
    raise SystemExit(4)


def main() -> None:
    database, migrator, runtime, password = sys.argv[1:5]
    module = importlib.import_module(
        "clinic.operations.migrations.0002_function_and_default_privileges"
    )
    raw = connect(database, migrator, password)
    raw.add_notice_handler(lambda diag: d.say(f"server {diag.severity}: {diag.message_primary}"))
    with raw.cursor() as cursor:
        cursor.execute(
            "SELECT current_user, (SELECT pg_get_userbyid(datdba) FROM pg_database "
            "WHERE datname = current_database()), current_database()"
        )
        who, owner, db = cursor.fetchone()
    d.say(
        f"connected as {who}; database {db} is owned by {owner}; runtime role under test: {runtime}"
    )
    try:
        with mock.patch.dict(settings.DATABASES["default"], {"USER": runtime}):
            module.restrict(None, _Editor(raw))
    except Exception as error:
        raw.rollback()
        d.say("RESULT:outcome=raised")
        d.say(f"RESULT:exception={error.__class__.__name__}: {error}")
    else:
        raw.commit()
        d.say("RESULT:outcome=ok")
    finally:
        raw.close()
    d.finish(0)


if __name__ == "__main__":
    main()
