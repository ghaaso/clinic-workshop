-- Drill (f) check 4: default privileges (pg_default_acl). G00-10 asked for them to be stated FOR ROLE
-- the migrator; operations 0002 does so.
\echo == default privileges ==
SELECT pg_get_userbyid(a.defaclrole) AS for_role,
       CASE a.defaclnamespace WHEN 0 THEN '(any schema)' ELSE a.defaclnamespace::regnamespace::text END AS in_schema,
       CASE a.defaclobjtype WHEN 'r' THEN 'tables' WHEN 'S' THEN 'sequences' WHEN 'f' THEN 'functions'
            WHEN 'T' THEN 'types' WHEN 'n' THEN 'schemas' ELSE a.defaclobjtype::text END AS on_objects,
       coalesce((SELECT string_agg(CASE WHEN x.grantee = 0 THEN 'PUBLIC' ELSE pg_get_userbyid(x.grantee) END
                                   || ':' || x.privilege_type, ' ' ORDER BY x.grantee, x.privilege_type)
                 FROM aclexplode(a.defaclacl) x WHERE x.grantee <> a.defaclrole), '(owner only)') AS granted_to_others,
       CASE
         WHEN pg_get_userbyid(a.defaclrole) <> 'clinic_migrator'
           THEN 'FLAG: default privileges set for a role other than clinic_migrator'
         WHEN EXISTS (SELECT 1 FROM aclexplode(a.defaclacl) x WHERE x.grantee = 0)
           THEN 'FLAG: default grant to PUBLIC'
         WHEN a.defaclobjtype = 'r' AND EXISTS (
                SELECT 1 FROM aclexplode(a.defaclacl) x
                WHERE pg_get_userbyid(x.grantee) = 'clinic_runtime'
                  AND x.privilege_type IN ('TRUNCATE', 'REFERENCES', 'TRIGGER'))
           THEN 'FLAG: the runtime table defaults include TRUNCATE, REFERENCES or TRIGGER'
         WHEN a.defaclobjtype = 'S' AND EXISTS (
                SELECT 1 FROM aclexplode(a.defaclacl) x
                WHERE pg_get_userbyid(x.grantee) = 'clinic_runtime' AND x.privilege_type = 'UPDATE')
           THEN 'FLAG: the runtime sequence defaults include UPDATE (setval)'
         ELSE 'ok'
       END AS verdict
FROM pg_default_acl a
ORDER BY 1, 2, 3;

\echo == the three defaults operations 0002 states for clinic_migrator ==
SELECT 'RESULT:function_default_without_public_execute=' || (count(*) > 0)::text
FROM pg_default_acl a
WHERE pg_get_userbyid(a.defaclrole) = 'clinic_migrator' AND a.defaclobjtype = 'f'
  AND NOT EXISTS (SELECT 1 FROM aclexplode(a.defaclacl) x WHERE x.grantee = 0);
SELECT 'RESULT:table_default_runtime_sIUD=' || (count(*) > 0)::text
FROM pg_default_acl a
WHERE pg_get_userbyid(a.defaclrole) = 'clinic_migrator' AND a.defaclobjtype = 'r'
  AND (SELECT count(*) FROM aclexplode(a.defaclacl) x
       WHERE pg_get_userbyid(x.grantee) = 'clinic_runtime'
         AND x.privilege_type IN ('SELECT', 'INSERT', 'UPDATE', 'DELETE')) = 4;
SELECT 'RESULT:sequence_default_runtime_usage_select=' || (count(*) > 0)::text
FROM pg_default_acl a
WHERE pg_get_userbyid(a.defaclrole) = 'clinic_migrator' AND a.defaclobjtype = 'S'
  AND (SELECT count(*) FROM aclexplode(a.defaclacl) x
       WHERE pg_get_userbyid(x.grantee) = 'clinic_runtime' AND x.privilege_type IN ('USAGE', 'SELECT')) = 2;
