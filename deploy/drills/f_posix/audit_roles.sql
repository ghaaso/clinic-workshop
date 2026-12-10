-- Drill (f) check 4: roles. Run as the PostgreSQL superuser against the clinic database, read-only.
-- Rows whose verdict starts with FLAG: are findings; "note:" rows need a human decision.
\echo == the two application roles (attributes) ==
SELECT rolname, rolsuper AS super, rolinherit AS inherit, rolcreaterole AS createrole,
       rolcreatedb AS createdb, rolcanlogin AS login, rolreplication AS repl,
       rolbypassrls AS bypassrls, rolconnlimit AS connlimit,
       CASE
         WHEN rolsuper OR rolcreaterole OR rolreplication OR rolbypassrls
           THEN 'FLAG: elevated attribute (SUPERUSER, CREATEROLE, REPLICATION or BYPASSRLS)'
         WHEN rolname = 'clinic_runtime' AND rolinherit
           THEN 'FLAG: the runtime role must be NOINHERIT'
         WHEN rolname = 'clinic_runtime' AND rolcreatedb
           THEN 'FLAG: the runtime role must be NOCREATEDB'
         WHEN rolname = 'clinic_runtime' AND NOT rolcanlogin
           THEN 'FLAG: the runtime role cannot log in'
         WHEN rolname = 'clinic_migrator' AND rolcreatedb
           THEN 'FLAG: the migrator has CREATEDB (only a development database needs it)'
         WHEN rolname = 'clinic_migrator' AND NOT rolcanlogin
           THEN 'FLAG: the migrator cannot log in'
         ELSE 'ok'
       END AS verdict
FROM pg_roles WHERE rolname IN ('clinic_migrator', 'clinic_runtime') ORDER BY rolname;

\echo == roles present (both must exist) ==
SELECT 'RESULT:application_roles_present=' || count(*) FROM pg_roles
WHERE rolname IN ('clinic_migrator', 'clinic_runtime');

\echo == memberships involving a clinic role (a member could SET ROLE into the other role) ==
SELECT g.rolname AS granted_role, m.rolname AS member, am.inherit_option AS inherit,
       am.set_option AS set_role, 'FLAG: membership involving a clinic role' AS verdict
FROM pg_auth_members am
JOIN pg_roles g ON g.oid = am.roleid
JOIN pg_roles m ON m.oid = am.member
WHERE m.rolname LIKE 'clinic%' OR g.rolname LIKE 'clinic%';

\echo == per-role and per-database configuration (search_path and others) ==
SELECT coalesce(d.datname, '(all databases)') AS database, coalesce(r.rolname, '(all roles)') AS role,
       s.setconfig::text AS settings
FROM pg_db_role_setting s
LEFT JOIN pg_database d ON d.oid = s.setdatabase
LEFT JOIN pg_roles r ON r.oid = s.setrole
ORDER BY 1, 2;

\echo == every other login role on the server (information) ==
SELECT rolname, rolsuper AS super, rolcreatedb AS createdb, rolcreaterole AS createrole
FROM pg_roles WHERE rolcanlogin AND rolname NOT LIKE 'pg\_%' ORDER BY rolname;

\echo == pg_hba rules (who may connect from where) ==
SELECT line_number AS line, type, database::text, user_name::text AS users, address, auth_method
FROM pg_hba_file_rules ORDER BY line_number;
