-- Drill (f) check 4: every table, view and materialized view outside the system schemas: owner, the
-- runtime role's EFFECTIVE privileges (S select, I insert, U update, D delete, T truncate,
-- R references, G trigger; '-' = not held), PUBLIC grants, and the guard triggers on the table.
-- Rows whose verdict starts with FLAG: are findings; "note:" rows are decisions the code already made
-- (kept UPDATE for row locks, kept DELETE) that a reviewer should be able to defend.
\echo == tables and views: owner, runtime privileges, guards ==
WITH rel AS (
  SELECT c.oid, n.nspname, c.relname, c.relkind, c.relowner, c.relacl,
         pg_get_userbyid(c.relowner) AS owner
  FROM pg_class c
  JOIN pg_namespace n ON n.oid = c.relnamespace
  WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f')
    AND n.nspname NOT IN ('pg_catalog', 'information_schema')
    AND n.nspname NOT LIKE 'pg\_toast%' AND n.nspname NOT LIKE 'pg\_temp%'
    AND NOT EXISTS (SELECT 1 FROM pg_depend d
                    WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid AND d.deptype = 'e')
), guards AS (
  SELECT t.tgrelid AS oid,
         bool_or(p.proname = 'clinic_refuse_change') AS append_only,
         string_agg(DISTINCT p.proname, ',') FILTER (
           WHERE (t.tgtype & 2) = 2 AND (t.tgtype & 24) <> 0) AS row_guards
  FROM pg_trigger t JOIN pg_proc p ON p.oid = t.tgfoid
  WHERE NOT t.tgisinternal
  GROUP BY t.tgrelid
), priv AS (
  SELECT rel.*, g.append_only, g.row_guards,
         has_table_privilege('clinic_runtime', rel.oid, 'SELECT') AS s,
         has_table_privilege('clinic_runtime', rel.oid, 'INSERT') AS i,
         has_table_privilege('clinic_runtime', rel.oid, 'UPDATE') AS u,
         has_table_privilege('clinic_runtime', rel.oid, 'DELETE') AS d,
         has_table_privilege('clinic_runtime', rel.oid, 'TRUNCATE') AS t,
         has_table_privilege('clinic_runtime', rel.oid, 'REFERENCES') AS r,
         has_table_privilege('clinic_runtime', rel.oid, 'TRIGGER') AS g,
         (SELECT string_agg(x.privilege_type, ',')
          FROM aclexplode(coalesce(rel.relacl, acldefault('r', rel.relowner))) x
          WHERE x.grantee = 0) AS public_priv
  FROM rel LEFT JOIN guards g ON g.oid = rel.oid
)
SELECT relname, relkind AS k, owner,
       concat(CASE WHEN s THEN 'S' ELSE '-' END, CASE WHEN i THEN 'I' ELSE '-' END,
              CASE WHEN u THEN 'U' ELSE '-' END, CASE WHEN d THEN 'D' ELSE '-' END,
              CASE WHEN t THEN 'T' ELSE '-' END, CASE WHEN r THEN 'R' ELSE '-' END,
              CASE WHEN g THEN 'G' ELSE '-' END) AS runtime,
       CASE WHEN append_only THEN 'append-only' ELSE '' END AS append_only,
       coalesce(row_guards, '') AS update_delete_guards,
       CASE
         WHEN owner <> 'clinic_migrator' THEN 'FLAG: owner is ' || owner
         WHEN t OR r OR g THEN 'FLAG: the runtime role holds TRUNCATE, REFERENCES or TRIGGER'
         WHEN relkind IN ('v', 'm') AND (i OR u OR d) THEN 'FLAG: the runtime role can write through a view'
         WHEN public_priv IS NOT NULL THEN 'FLAG: PUBLIC holds ' || public_priv
         WHEN append_only AND d THEN 'FLAG: append-only table, the runtime role keeps DELETE'
         WHEN relname = 'django_migrations' AND (i OR u OR d)
           THEN 'FLAG: the runtime role can write the migration history'
         WHEN append_only AND u THEN 'note: append-only table, UPDATE kept for row locks (the trigger refuses it)'
         WHEN row_guards IS NOT NULL AND d THEN 'note: guard trigger on UPDATE/DELETE, the runtime role keeps DELETE'
         WHEN row_guards IS NOT NULL AND u THEN 'note: guard trigger on UPDATE/DELETE, the runtime role keeps UPDATE'
         WHEN NOT s THEN 'note: the runtime role cannot read this relation'
         ELSE 'ok'
       END AS verdict
FROM priv
ORDER BY relname;

\echo == counts by owner and kind (every non-system relation; anything not owned by clinic_migrator is a finding) ==
SELECT pg_get_userbyid(c.relowner) AS owner, c.relkind AS kind, count(*) AS objects,
       CASE WHEN pg_get_userbyid(c.relowner) = 'clinic_migrator' THEN 'ok'
            ELSE 'FLAG: objects not owned by clinic_migrator' END AS verdict
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S', 'c')
  AND n.nspname NOT IN ('pg_catalog', 'information_schema')
  AND n.nspname NOT LIKE 'pg\_toast%' AND n.nspname NOT LIKE 'pg\_temp%'
  AND NOT EXISTS (SELECT 1 FROM pg_depend d
                  WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid AND d.deptype = 'e')
GROUP BY 1, 2 ORDER BY 1, 2;

\echo == tables where the runtime role holds DELETE and no guard trigger refuses UPDATE or DELETE (information) ==
SELECT c.relname
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r', 'p') AND n.nspname = 'public'
  AND has_table_privilege('clinic_runtime', c.oid, 'DELETE')
  AND NOT EXISTS (SELECT 1 FROM pg_trigger t
                  WHERE t.tgrelid = c.oid AND NOT t.tgisinternal
                    AND (t.tgtype & 2) = 2 AND (t.tgtype & 24) <> 0)
ORDER BY 1;

\echo == column-level grants (information; none expected) ==
SELECT c.relname, a.attname, a.attacl::text
FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE a.attacl IS NOT NULL AND a.attnum > 0 AND NOT a.attisdropped AND n.nspname = 'public'
ORDER BY 1, 2;

\echo == objects (of any kind) owned by roles in this database, from pg_shdepend ==
SELECT pg_get_userbyid(refobjid) AS owner, classid::regclass::text AS object_class, count(*) AS objects,
       CASE WHEN pg_get_userbyid(refobjid) = 'clinic_migrator' THEN 'ok'
            ELSE 'FLAG: owned by ' || pg_get_userbyid(refobjid) END AS verdict
FROM pg_shdepend
WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
  AND deptype = 'o' AND refclassid = 'pg_authid'::regclass
GROUP BY refobjid, classid ORDER BY 1, 2;

\echo == row-level security and policies (information) ==
SELECT c.relname, c.relrowsecurity AS rls, c.relforcerowsecurity AS forced
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'public' AND c.relkind = 'r' AND c.relrowsecurity
ORDER BY 1;
