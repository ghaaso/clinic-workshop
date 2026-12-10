-- Drill (f) check 4: sequences, functions (S02 revoked EXECUTE from PUBLIC), types.
\echo == sequences: owner and the runtime role's effective privileges (U usage, S select, W update/setval) ==
SELECT c.relname AS sequence, pg_get_userbyid(c.relowner) AS owner,
       concat(CASE WHEN has_sequence_privilege('clinic_runtime', c.oid, 'USAGE') THEN 'U' ELSE '-' END,
              CASE WHEN has_sequence_privilege('clinic_runtime', c.oid, 'SELECT') THEN 'S' ELSE '-' END,
              CASE WHEN has_sequence_privilege('clinic_runtime', c.oid, 'UPDATE') THEN 'W' ELSE '-' END) AS runtime,
       CASE
         WHEN pg_get_userbyid(c.relowner) <> 'clinic_migrator' THEN 'FLAG: owner is ' || pg_get_userbyid(c.relowner)
         WHEN has_sequence_privilege('clinic_runtime', c.oid, 'UPDATE') THEN 'FLAG: the runtime role may call setval'
         WHEN EXISTS (SELECT 1 FROM aclexplode(coalesce(c.relacl, acldefault('s', c.relowner))) x WHERE x.grantee = 0)
           THEN 'FLAG: PUBLIC holds a privilege on this sequence'
         WHEN NOT has_sequence_privilege('clinic_runtime', c.oid, 'USAGE') THEN 'note: the runtime role cannot call nextval'
         ELSE 'ok'
       END AS verdict
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind = 'S' AND n.nspname NOT IN ('pg_catalog', 'information_schema')
  AND n.nspname NOT LIKE 'pg\_toast%' AND n.nspname NOT LIKE 'pg\_temp%'
ORDER BY 1;

\echo == functions: owner, language, SECURITY DEFINER, pinned search_path, PUBLIC EXECUTE, runtime EXECUTE ==
SELECT p.oid::regprocedure::text AS function, pg_get_userbyid(p.proowner) AS owner, l.lanname AS lang,
       p.prosecdef AS secdef,
       coalesce(array_to_string(p.proconfig, ';'), '') AS config,
       EXISTS (SELECT 1 FROM aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) x
               WHERE x.grantee = 0 AND x.privilege_type = 'EXECUTE') AS public_exec,
       has_function_privilege('clinic_runtime', p.oid, 'EXECUTE') AS runtime_exec,
       (p.prorettype = 'trigger'::regtype) AS is_trigger,
       CASE
         WHEN pg_get_userbyid(p.proowner) <> 'clinic_migrator' THEN 'FLAG: owner is ' || pg_get_userbyid(p.proowner)
         WHEN EXISTS (SELECT 1 FROM aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) x
                      WHERE x.grantee = 0 AND x.privilege_type = 'EXECUTE')
           THEN 'FLAG: PUBLIC holds EXECUTE'
         WHEN p.prosecdef THEN 'FLAG: SECURITY DEFINER (runs with the owner''s rights)'
         WHEN position('search_path=pg_catalog, public, pg_temp' IN coalesce(array_to_string(p.proconfig, ';'), '')) = 0
           THEN 'FLAG: search_path is not pinned to pg_catalog, public, pg_temp'
         WHEN has_function_privilege('clinic_runtime', p.oid, 'EXECUTE') AND p.prorettype = 'trigger'::regtype
           THEN 'note: the runtime role holds EXECUTE on a trigger function (firing a trigger does not need it)'
         WHEN has_function_privilege('clinic_runtime', p.oid, 'EXECUTE')
           THEN 'note: helper granted to the runtime role (must only read and raise)'
         ELSE 'ok'
       END AS verdict
FROM pg_proc p
JOIN pg_namespace n ON n.oid = p.pronamespace
JOIN pg_language l ON l.oid = p.prolang
WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
  AND n.nspname NOT LIKE 'pg\_toast%' AND n.nspname NOT LIKE 'pg\_temp%'
  AND NOT EXISTS (SELECT 1 FROM pg_depend d
                  WHERE d.classid = 'pg_proc'::regclass AND d.objid = p.oid AND d.deptype = 'e')
ORDER BY 1;

\echo == can the runtime role call a guard function directly? (a trigger function cannot be called anyway) ==
SELECT p.proname, has_function_privilege('clinic_runtime', p.oid, 'EXECUTE') AS runtime_exec
FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
WHERE n.nspname = 'public' AND p.proname IN ('clinic_refuse_change', 'clinic_check_journal')
ORDER BY 1;

\echo == user-defined types, domains and enums outside the system schemas (owner) ==
SELECT n.nspname, t.typname, t.typtype, pg_get_userbyid(t.typowner) AS owner,
       CASE WHEN pg_get_userbyid(t.typowner) = 'clinic_migrator' THEN 'ok'
            ELSE 'FLAG: owner is ' || pg_get_userbyid(t.typowner) END AS verdict
FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace
WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
  AND n.nspname NOT LIKE 'pg\_toast%' AND n.nspname NOT LIKE 'pg\_temp%'
  AND t.typtype IN ('e', 'd', 'r', 'm')
  AND NOT EXISTS (SELECT 1 FROM pg_depend d
                  WHERE d.classid = 'pg_type'::regclass AND d.objid = t.oid AND d.deptype = 'e')
ORDER BY 1, 2;

\echo == event triggers (information; none expected) ==
SELECT evtname, evtevent, pg_get_userbyid(evtowner) AS owner FROM pg_event_trigger ORDER BY 1;
