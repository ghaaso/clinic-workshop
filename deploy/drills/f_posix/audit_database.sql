-- Drill (f) check 4: database owner and ACL, schemas, what the runtime role may create.
\echo == database owner ==
SELECT datname, pg_get_userbyid(datdba) AS owner,
       CASE WHEN pg_get_userbyid(datdba) = 'clinic_migrator' THEN 'ok'
            ELSE 'FLAG: the database is not owned by clinic_migrator (operations 0002 cannot revoke TEMPORARY then)'
       END AS verdict
FROM pg_database WHERE datname = current_database();

\echo == database ACL (the built-in default is used when datacl is empty) ==
SELECT d.datname, CASE WHEN x.grantee = 0 THEN 'PUBLIC' ELSE pg_get_userbyid(x.grantee) END AS grantee,
       x.privilege_type AS privilege, x.is_grantable AS grantable,
       CASE
         WHEN x.grantee = 0 AND x.privilege_type = 'TEMPORARY' THEN 'FLAG: PUBLIC may create temporary tables'
         WHEN x.grantee = 0 AND x.privilege_type = 'CREATE' THEN 'FLAG: PUBLIC may create schemas'
         WHEN x.grantee = 0 AND x.privilege_type = 'CONNECT'
           THEN 'FLAG: PUBLIC may connect (the roles script revokes ALL from PUBLIC; pg_hba is then the only gate)'
         WHEN pg_get_userbyid(x.grantee) = 'clinic_runtime' AND x.privilege_type IN ('TEMPORARY', 'CREATE')
           THEN 'FLAG: the runtime role holds ' || x.privilege_type
         WHEN x.grantee NOT IN (0, d.datdba) AND pg_get_userbyid(x.grantee) <> 'clinic_runtime'
           THEN 'FLAG: unexpected grantee'
         ELSE 'ok'
       END AS verdict
FROM pg_database d
CROSS JOIN LATERAL aclexplode(coalesce(d.datacl, acldefault('d', d.datdba))) x
WHERE d.datname = current_database()
ORDER BY 2, 3;

\echo == schemas: owner and ACL ==
SELECT n.nspname, pg_get_userbyid(n.nspowner) AS owner,
       CASE WHEN x.grantee = 0 THEN 'PUBLIC' ELSE pg_get_userbyid(x.grantee) END AS grantee,
       x.privilege_type AS privilege,
       CASE
         WHEN x.grantee = 0 AND x.privilege_type = 'CREATE' THEN 'FLAG: PUBLIC may CREATE in this schema'
         WHEN pg_get_userbyid(x.grantee) = 'clinic_runtime' AND x.privilege_type = 'CREATE'
           THEN 'FLAG: the runtime role may CREATE in this schema'
         WHEN n.nspname = 'public' AND pg_get_userbyid(n.nspowner) NOT IN ('clinic_migrator', 'pg_database_owner')
           THEN 'FLAG: the public schema has an unexpected owner'
         ELSE 'ok'
       END AS verdict
FROM pg_namespace n
CROSS JOIN LATERAL aclexplode(coalesce(n.nspacl, acldefault('n', n.nspowner))) x
WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
  AND n.nspname NOT LIKE 'pg\_toast%' AND n.nspname NOT LIKE 'pg\_temp%'
ORDER BY 1, 3, 4;

\echo == what the runtime role may do at database and schema level (effective) ==
SELECT has_database_privilege('clinic_runtime', current_database(), 'CONNECT') AS connect,
       has_database_privilege('clinic_runtime', current_database(), 'CREATE') AS create_schema,
       has_database_privilege('clinic_runtime', current_database(), 'TEMPORARY') AS temporary,
       has_schema_privilege('clinic_runtime', 'public', 'USAGE') AS public_usage,
       has_schema_privilege('clinic_runtime', 'public', 'CREATE') AS public_create,
       CASE
         WHEN has_database_privilege('clinic_runtime', current_database(), 'CREATE')
           THEN 'FLAG: the runtime role can create schemas'
         WHEN has_database_privilege('clinic_runtime', current_database(), 'TEMPORARY')
           THEN 'FLAG: the runtime role can create temporary tables'
         WHEN has_schema_privilege('clinic_runtime', 'public', 'CREATE')
           THEN 'FLAG: the runtime role can create objects in public'
         WHEN NOT has_database_privilege('clinic_runtime', current_database(), 'CONNECT')
           THEN 'FLAG: the runtime role cannot connect'
         ELSE 'ok'
       END AS verdict;

\echo == installed extensions (information) ==
SELECT extname, extversion, pg_get_userbyid(extowner) AS owner FROM pg_extension ORDER BY 1;
