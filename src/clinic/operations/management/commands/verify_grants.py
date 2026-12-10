# ruff: noqa: E501, S608 - catalog SQL reads best on long lines; every f-string and format() below
# interpolates only constants of this module, never input.
"""Verify every role grant the migrations set (S11, F-S11-1, F-S11-2, G00-10, G02-19).

Reads the PostgreSQL catalogs through the connection it is given (the runtime role in production:
the catalogs are readable by anyone) and prints one PASS, FAIL or INFO line per check. It exits
non-zero if any check fails, so provisioning, the release script and the restore script can stop on
it. It never changes anything.

What it asserts, and why it is a command and not only a migration:
- ``operations/0002`` revokes TEMPORARY on the database with a database-level ACL change, which a
  ``pg_dump`` of the database does not carry. A restored or freshly provisioned database gets the
  grant back from the role script and 0002 never repeats (F-S11-2). Run this after every restore.
- The role script gives the migrator CREATEDB for local test databases; a host must not
  (``--production``, F-S11-1).
- Table, sequence and function grants and the default privileges the migrations set must survive a
  restore, and nothing may be owned by another role or readable by PUBLIC.

The checks are negative as much as positive: the runtime role must not hold TRUNCATE, REFERENCES or
TRIGGER, must not write the migration history or a view, must not delete from an append-only table,
and PUBLIC must hold nothing on any clinic object.
"""

from __future__ import annotations

from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import connections

Result = tuple[str, str]  # (PASS | FAIL | INFO, message)

# Every non-system schema (GT-16): the checks below are not limited to ``public``.
_USER_SCHEMA = "n.nspname NOT LIKE 'pg\\_%%' AND n.nspname <> 'information_schema'"

# Object kinds that carry an owner, with the catalog, its owner column and a name expression (GT-15). The runtime role must
# own none of them in this database, and no database in the cluster. Large objects need no grant to create, so they are
# listed here; objects in OTHER databases of the cluster are not visible from this connection (only the databases themselves).
OWNED_KINDS: tuple[tuple[str, str, str, str], ...] = (
    ("class", "pg_class", "relowner", "relname"),
    ("function", "pg_proc", "proowner", "proname"),
    ("schema", "pg_namespace", "nspowner", "nspname"),
    ("type", "pg_type", "typowner", "typname"),
    ("large object", "pg_largeobject_metadata", "lomowner", "oid"),
    ("operator", "pg_operator", "oprowner", "oprname"),
    ("operator class", "pg_opclass", "opcowner", "opcname"),
    ("operator family", "pg_opfamily", "opfowner", "opfname"),
    ("collation", "pg_collation", "collowner", "collname"),
    ("conversion", "pg_conversion", "conowner", "conname"),
    ("text search configuration", "pg_ts_config", "cfgowner", "cfgname"),
    ("text search dictionary", "pg_ts_dict", "dictowner", "dictname"),
    ("statistics object", "pg_statistic_ext", "stxowner", "stxname"),
    ("extension", "pg_extension", "extowner", "extname"),
    ("event trigger", "pg_event_trigger", "evtowner", "evtname"),
    ("foreign data wrapper", "pg_foreign_data_wrapper", "fdwowner", "fdwname"),
    ("foreign server", "pg_foreign_server", "srvowner", "srvname"),
    ("publication", "pg_publication", "pubowner", "pubname"),
    ("language", "pg_language", "lanowner", "lanname"),
    ("database", "pg_database", "datdba", "datname"),
)

_NOT_EXTENSION = (
    "NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = '{catalog}'::regclass "
    "AND d.objid = {alias}.oid AND d.deptype = 'e')"
)


def _rows(cursor: Any, sql: str, params: list[Any] | None = None) -> list[tuple[Any, ...]]:
    cursor.execute(sql, params or [])
    return list(cursor.fetchall())


def _names(rows: list[tuple[Any, ...]], limit: int = 6) -> str:
    names = [str(row[0]) for row in rows]
    shown = ", ".join(names[:limit])
    return shown + (f" and {len(names) - limit} more" if len(names) > limit else "")


def check_bypass(cursor: Any, runtime: str, check: Any) -> None:
    """Triggers are skipped when ``session_replication_role`` is not ``origin``: the runtime role must be unable to
    set it (a parameter grant), no role or database setting may name it (a roles dump carries role settings into a
    restore), and this session must run with ``origin``."""
    can_set = _rows(
        cursor,
        "SELECT CASE WHEN current_setting('server_version_num')::int >= 150000 "
        "THEN has_parameter_privilege(%s, 'session_replication_role', 'SET') ELSE false END",
        [runtime],
    )[0][0]
    check(not can_set, f"{runtime} has no SET privilege on session_replication_role")
    named = _rows(
        cursor,
        "SELECT s.setdatabase, s.setrole FROM pg_db_role_setting s, unnest(s.setconfig) c "
        "WHERE c LIKE 'session\\_replication\\_role=%%'",
    )
    check(
        not named,
        f"no role or database setting names session_replication_role ({len(named)} found)",
    )
    current = _rows(cursor, "SHOW session_replication_role")[0][0]
    check(
        current == "origin", f"session_replication_role is origin in this session (it is {current})"
    )


def server_version(cursor: Any) -> int:
    return int(_rows(cursor, "SHOW server_version_num")[0][0])


def check_parameter_grants(cursor: Any, runtime: str, check: Any) -> None:
    """GT-12: no parameter privilege at all (SET or ALTER SYSTEM, on any parameter) for the runtime role or PUBLIC. The
    ``session_replication_role`` check above is the one that matters most, but a grant on any parameter (``fsync``,
    ``log_statement``, ``session_preload_libraries``...) is a way to change how the server behaves."""
    if server_version(cursor) < 150000:
        return  # parameter privileges do not exist before PostgreSQL 15
    granted = _rows(
        cursor,
        "SELECT p.parname || ':' || x.privilege_type FROM pg_parameter_acl p, aclexplode(p.paracl) x "
        "WHERE x.grantee = 0 OR x.grantee = (SELECT oid FROM pg_roles WHERE rolname = %s)",
        [runtime],
    )
    check(
        not granted,
        f"no parameter privilege (SET or ALTER SYSTEM) is granted to {runtime} or PUBLIC ({_names(granted) or 'none'})",
    )


def owned_objects(cursor: Any, runtime: str) -> list[tuple[Any, ...]]:
    sql = " UNION ALL ".join(
        f"SELECT '{label} ' || t.{name}::text FROM {catalog} t JOIN pg_roles r ON r.oid = t.{owner} WHERE r.rolname = %s"
        for label, catalog, owner, name in OWNED_KINDS
    )
    return _rows(cursor, sql, [runtime] * len(OWNED_KINDS))


def check_other_schemas(cursor: Any, runtime: str, owner: str, check: Any) -> None:
    """Beyond schema public: no CREATE for the runtime role in any non-system schema, and nothing owned by it."""
    schemas = _rows(
        cursor,
        "SELECT n.nspname, has_schema_privilege(%s, n.oid, 'CREATE') FROM pg_namespace n "
        "WHERE n.nspname NOT LIKE 'pg\\_%%' AND n.nspname <> 'information_schema'",
        [runtime],
    )
    creatable = [row[0] for row in schemas if row[1]]
    check(
        not creatable,
        f"{runtime} has CREATE on no schema ({_names([(s,) for s in creatable]) or 'none'})",
    )
    owned = owned_objects(cursor, runtime)
    kinds = ", ".join(label for label, *_ in OWNED_KINDS)
    check(
        not owned,
        f"{runtime} owns none of these kinds of object in this database, nor any database: {kinds} ({_names(owned) or 'none'})",
    )
    columns = _rows(
        cursor,
        "SELECT n.nspname || '.' || c.relname || '.' || a.attname FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
        "JOIN pg_namespace n ON n.oid = c.relnamespace, aclexplode(a.attacl) x "
        f"WHERE {_USER_SCHEMA} AND a.attacl IS NOT NULL AND NOT a.attisdropped "
        "AND (x.grantee = 0 OR x.grantee = (SELECT oid FROM pg_roles WHERE rolname = %s))",
        [runtime],
    )
    check(
        not columns,
        f"{runtime} and PUBLIC hold no column-level grant in any schema ({_names(columns) or 'none'}); has_table_privilege cannot see these",
    )


def verify(cursor: Any, runtime: str, *, production: bool) -> list[Result]:
    out: list[Result] = []

    def check(ok: bool, message: str) -> None:
        out.append(("PASS" if ok else "FAIL", message))

    # -- the two roles ------------------------------------------------------------------
    owner_row = _rows(
        cursor,
        "SELECT r.rolname, r.rolsuper, r.rolcreatedb, r.rolcreaterole, r.rolreplication, "
        "r.rolbypassrls FROM pg_database d JOIN pg_roles r ON r.oid = d.datdba "
        "WHERE d.datname = current_database()",
    )[0]
    owner = str(owner_row[0])
    check(owner != runtime, f"the database owner ({owner}) is not the runtime role ({runtime})")
    check(
        not (owner_row[1] or owner_row[3] or owner_row[4] or owner_row[5]),
        f"owner {owner} has no SUPERUSER, CREATEROLE, REPLICATION or BYPASSRLS",
    )
    if production:
        check(
            not owner_row[2],
            f"owner {owner} has no CREATEDB (a host must not; only a development database needs it)",
        )
    else:
        out.append(
            ("INFO", f"owner {owner} CREATEDB={owner_row[2]} (not checked without --production)")
        )
    run = _rows(
        cursor,
        "SELECT rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls, rolinherit, "
        "rolcanlogin FROM pg_roles WHERE rolname = %s",
        [runtime],
    )[0]
    check(
        not (run[0] or run[1] or run[2] or run[3] or run[4]),
        f"runtime role {runtime} has no SUPERUSER, CREATEDB, CREATEROLE, REPLICATION or BYPASSRLS",
    )
    check(not run[5] and bool(run[6]), f"runtime role {runtime} is NOINHERIT and can log in")
    members = _rows(
        cursor,
        "SELECT g.rolname, m.rolname FROM pg_auth_members am "
        "JOIN pg_roles g ON g.oid = am.roleid JOIN pg_roles m ON m.oid = am.member "
        "WHERE m.rolname = ANY(%s) OR g.rolname = ANY(%s)",
        [[runtime, owner], [runtime, owner]],
    )
    check(not members, f"no role membership involves {runtime} or {owner} ({len(members)} found)")

    # -- the database (the ACL a dump does not carry: F-S11-2) -------------------------------
    priv = {
        name: _rows(
            cursor, f"SELECT has_database_privilege(%s, current_database(), '{name}')", [runtime]
        )[0][0]
        for name in ("CONNECT", "TEMPORARY", "CREATE")
    }
    check(bool(priv["CONNECT"]), f"{runtime} can CONNECT to the database")
    check(
        not priv["TEMPORARY"],
        f"{runtime} has no TEMPORARY on the database (operations 0002; F-S11-2)",
    )
    check(not priv["CREATE"], f"{runtime} has no CREATE on the database")
    public_db = [
        str(r[0])
        for r in _rows(
            cursor,
            "SELECT a.privilege_type FROM pg_database d, "
            "aclexplode(coalesce(d.datacl, acldefault('d', d.datdba))) a "
            "WHERE d.datname = current_database() AND a.grantee = 0",
        )
    ]
    check(
        not ({"TEMPORARY", "CREATE"} & set(public_db)),
        f"PUBLIC has no TEMPORARY or CREATE on the database (holds: {', '.join(public_db) or 'nothing'})",
    )
    if production:
        check(
            "CONNECT" not in public_db,
            "PUBLIC has no CONNECT on the database (the role script revokes it)",
        )
    schema = _rows(
        cursor,
        "SELECT has_schema_privilege(%s, 'public', 'USAGE'), has_schema_privilege(%s, 'public', 'CREATE')",
        [runtime, runtime],
    )[0]
    check(bool(schema[0]) and not schema[1], f"{runtime} has USAGE and no CREATE on schema public")
    public_schema = [
        str(r[0])
        for r in _rows(
            cursor,
            "SELECT a.privilege_type FROM pg_namespace n, "
            "aclexplode(coalesce(n.nspacl, acldefault('n', n.nspowner))) a "
            "WHERE n.nspname = 'public' AND a.grantee = 0",
        )
    ]
    check("CREATE" not in public_schema, "PUBLIC has no CREATE on schema public")

    # -- tables, views, materialized views ----------------------------------------------------
    # PostgreSQL 17 adds the MAINTAIN table privilege (VACUUM, ANALYZE, REINDEX, CLUSTER, REFRESH, LOCK): GT-13.
    has_maintain = server_version(cursor) >= 170000
    relations = _rows(
        cursor,
        "WITH guards AS (SELECT t.tgrelid AS oid, bool_or(p.proname = 'clinic_refuse_change') AS append_only "
        "  FROM pg_trigger t JOIN pg_proc p ON p.oid = t.tgfoid WHERE NOT t.tgisinternal GROUP BY t.tgrelid) "
        "SELECT c.relname, c.relkind, pg_get_userbyid(c.relowner), "
        "  has_table_privilege(%s, c.oid, 'SELECT'), has_table_privilege(%s, c.oid, 'INSERT'), "
        "  has_table_privilege(%s, c.oid, 'UPDATE'), has_table_privilege(%s, c.oid, 'DELETE'), "
        "  has_table_privilege(%s, c.oid, 'TRUNCATE'), has_table_privilege(%s, c.oid, 'REFERENCES'), "
        "  has_table_privilege(%s, c.oid, 'TRIGGER'), coalesce(g.append_only, false), "
        "  EXISTS (SELECT 1 FROM aclexplode(coalesce(c.relacl, acldefault('r', c.relowner))) x WHERE x.grantee = 0), "
        + ("has_table_privilege(%s, c.oid, 'MAINTAIN') " if has_maintain else "false ")
        + "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "LEFT JOIN guards g ON g.oid = c.oid "
        f"WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f') AND {_USER_SCHEMA} AND "
        + _NOT_EXTENSION.format(catalog="pg_class", alias="c")
        + " ORDER BY c.relname",
        [runtime] * (8 if has_maintain else 7),
    )
    bad: dict[str, list[tuple[Any, ...]]] = {
        "owner": [],
        "select": [],
        "extra": [],
        "view_write": [],
        "public": [],
        "append_only": [],
        "history": [],
    }
    for name, kind, rel_owner, s, i, u, d, t, r, g, append_only, public, maintain in relations:
        if rel_owner != owner:
            bad["owner"].append((name,))
        if not s:
            bad["select"].append((name,))
        if t or r or g or maintain:
            bad["extra"].append((name,))
        if kind in ("v", "m") and (i or u or d):
            bad["view_write"].append((name,))
        if public:
            bad["public"].append((name,))
        if append_only and d:
            bad["append_only"].append((name,))
        if name == "django_migrations" and (i or u or d):
            bad["history"].append((name,))
    n = len(relations)
    check(
        not bad["owner"],
        f"all {n} tables and views are owned by {owner} ({_names(bad['owner']) or 'none differ'})",
    )
    check(
        not bad["select"],
        f"{runtime} can read all {n} tables ({_names(bad['select']) or 'none unreadable'})",
    )
    check(
        not bad["extra"],
        f"{runtime} holds no TRUNCATE, REFERENCES, TRIGGER or MAINTAIN on any table ({_names(bad['extra']) or 'none'})",
    )
    check(
        not bad["view_write"],
        f"{runtime} cannot write through a view ({_names(bad['view_write']) or 'none'})",
    )
    check(
        not bad["public"], f"PUBLIC holds nothing on any table ({_names(bad['public']) or 'none'})"
    )
    check(
        not bad["append_only"],
        f"{runtime} cannot DELETE from an append-only table ({_names(bad['append_only']) or 'none'})",
    )
    check(
        not bad["history"],
        f"{runtime} cannot write the migration history ({_names(bad['history']) or 'read only'})",
    )
    # D11-18: the owner's real-data authorization is written from the console only (migrator).
    authorization = [
        row for row in relations if row[0] == "clinic_operations_realdataauthorization"
    ]
    check(
        len(authorization) == 1 and not any(authorization[0][4:7]) and authorization[0][10],
        f"{runtime} can only read the real-data authorization (no INSERT, UPDATE or DELETE; append-only)",
    )
    # The grants above are only half of a guard: the trigger that refuses the change must exist and be enabled
    # (a trigger disabled by an administrator, or lost in a restore, would leave the reduced grants as the only barrier).
    triggers = _rows(
        cursor,
        "SELECT c.relname || '.' || t.tgname, t.tgenabled FROM pg_trigger t "
        "JOIN pg_class c ON c.oid = t.tgrelid JOIN pg_namespace n ON n.oid = c.relnamespace "
        f"WHERE {_USER_SCHEMA} AND NOT t.tgisinternal",
    )
    disabled = [row for row in triggers if row[1] != "O"]
    check(
        bool(triggers) and not disabled,
        f"all {len(triggers)} guard and check triggers in every non-system schema are enabled ({_names(disabled) or 'none disabled'})",
    )
    append_total = sum(1 for row in relations if row[10])
    reduced = sum(
        1 for row in relations if row[1] in ("r", "p") and not (row[4] and row[5] and row[6])
    )
    out.append(
        (
            "INFO",
            f"{append_total} append-only tables; {reduced} tables where {runtime} lacks INSERT, UPDATE or DELETE (deliberate reductions, listed in the S02, S07 and S08 migrations)",
        )
    )

    # -- sequences ---------------------------------------------------------------------------
    sequences = _rows(
        cursor,
        "SELECT c.relname, pg_get_userbyid(c.relowner), has_sequence_privilege(%s, c.oid, 'USAGE'), "
        "has_sequence_privilege(%s, c.oid, 'SELECT'), has_sequence_privilege(%s, c.oid, 'UPDATE'), "
        "EXISTS (SELECT 1 FROM aclexplode(coalesce(c.relacl, acldefault('s', c.relowner))) x WHERE x.grantee = 0) "
        "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        f"WHERE c.relkind = 'S' AND {_USER_SCHEMA} AND "
        + _NOT_EXTENSION.format(catalog="pg_class", alias="c"),
        [runtime] * 3,
    )
    badseq = [
        row for row in sequences if row[1] != owner or not (row[2] and row[3]) or row[4] or row[5]
    ]
    check(
        not badseq,
        f"all {len(sequences)} sequences: owner {owner}, {runtime} USAGE and SELECT only, nothing for PUBLIC ({_names(badseq) or 'none differ'})",
    )

    # -- functions ---------------------------------------------------------------------------
    functions = _rows(
        cursor,
        "SELECT p.oid::regprocedure::text, pg_get_userbyid(p.proowner), p.prosecdef, "
        "coalesce(array_to_string(p.proconfig, ';'), ''), "
        "EXISTS (SELECT 1 FROM aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) x "
        "  WHERE x.grantee = 0 AND x.privilege_type = 'EXECUTE'), "
        "has_function_privilege(%s, p.oid, 'EXECUTE') "
        "FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
        f"WHERE {_USER_SCHEMA} AND " + _NOT_EXTENSION.format(catalog="pg_proc", alias="p"),
        [runtime],
    )
    badfn = [
        row
        for row in functions
        if row[1] != owner
        or row[2]
        or row[4]
        or "search_path=pg_catalog, public, pg_temp" not in row[3]
    ]
    check(
        not badfn,
        f"all {len(functions)} functions in every non-system schema: owner {owner}, no SECURITY DEFINER, pinned search_path, no PUBLIC EXECUTE ({_names(badfn) or 'none differ'})",
    )
    out.append(
        (
            "INFO",
            f"{sum(1 for row in functions if row[5])} functions are executable by {runtime} (granted by operations/dbguards)",
        )
    )

    # -- default privileges the migrations state for the owner ---------------------------------
    defaults = _rows(
        cursor,
        "SELECT pg_get_userbyid(a.defaclrole), a.defaclobjtype, a.defaclnamespace::regnamespace::text, "
        "coalesce((SELECT string_agg(CASE WHEN x.grantee = 0 THEN 'PUBLIC' ELSE pg_get_userbyid(x.grantee) END || ':' || x.privilege_type, ' ') "
        "  FROM aclexplode(a.defaclacl) x WHERE x.grantee <> a.defaclrole), '') "
        "FROM pg_default_acl a",
    )
    other_roles = [row for row in defaults if row[0] != owner]
    check(
        not other_roles,
        f"default privileges exist only for {owner} ({len(other_roles)} entries for other roles)",
    )
    public_default = [row for row in defaults if "PUBLIC:" in row[3]]
    check(not public_default, "no default privilege grants anything to PUBLIC")
    tables_default = [
        row for row in defaults if row[0] == owner and row[1] == "r" and row[2] == "public"
    ]
    seq_default = [
        row for row in defaults if row[0] == owner and row[1] == "S" and row[2] == "public"
    ]
    fn_default = [row for row in defaults if row[0] == owner and row[1] == "f"]
    check(
        bool(tables_default)
        and all(
            f"{runtime}:{p}" in tables_default[0][3]
            for p in ("SELECT", "INSERT", "UPDATE", "DELETE")
        )
        and not any(
            f"{runtime}:{p}" in tables_default[0][3]
            for p in ("TRUNCATE", "REFERENCES", "TRIGGER", "MAINTAIN")
        ),
        f"default table privileges for {owner} in public give {runtime} SELECT, INSERT, UPDATE and DELETE only",
    )
    check(
        bool(seq_default)
        and all(f"{runtime}:{p}" in seq_default[0][3] for p in ("USAGE", "SELECT"))
        and f"{runtime}:UPDATE" not in seq_default[0][3],
        f"default sequence privileges for {owner} in public give {runtime} USAGE and SELECT only",
    )
    check(
        bool(fn_default),
        f"default function privileges for {owner} revoke EXECUTE from PUBLIC (operations 0002)",
    )
    # -- ways around the guards (GS-01, GS-02, GS-10) ------------------------------------------
    check_bypass(cursor, runtime, check)
    check_parameter_grants(cursor, runtime, check)
    check_other_schemas(cursor, runtime, owner, check)
    return out


class Command(BaseCommand):
    help = "Verify the database roles, ownership and grants the migrations set (read only)."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--database", default="default")
        parser.add_argument(
            "--production",
            action="store_true",
            help="also require what only a host guarantees: no CREATEDB on the owner role, "
            "no CONNECT for PUBLIC",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        connection = connections[options["database"]]
        runtime = connection.settings_dict["USER"]
        with connection.cursor() as cursor:
            results = verify(cursor, runtime, production=bool(options["production"]))
        failed = 0
        for status, message in results:
            self.stdout.write(f"{status:<5} {message}")
            failed += status == "FAIL"
        if failed:
            raise CommandError(f"verify_grants: {failed} check(s) failed")
        self.stdout.write("verify_grants: all checks passed")
