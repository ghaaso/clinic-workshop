#!/usr/bin/env bash
# Drill (n): every guard that `verify_grants --production` checks and that no migrator-level statement can break in a unit
# test (GT-17) is broken once as the database SUPERUSER in a SCRATCH database (s11_scratch: the schema of `clinic` copied with
# pg_dump -s, nothing else), and verify_grants, run as the application's own runtime role through the production settings,
# must fail with the matching message; the statement is then undone and verify_grants must pass again. Includes the three
# routes that switch the guard triggers off (SET on session_replication_role granted, a role setting naming it, a database
# setting making the session `replica`), a parameter privilege on another parameter for PUBLIC and for the runtime role, role
# attributes, a table owned by someone else, default privileges of another role, large objects and databases owned by the
# runtime role, a SECURITY DEFINER function and a PUBLIC-readable table in another schema.
#   deploy/drills/n_grants_negatives.sh
# Precondition: provisioned VM at a commit that contains the current verify_grants. The `clinic` database is not touched; role
# attributes and parameter grants are cluster-wide and are reverted within seconds of each case.
set -uo pipefail
. "$(dirname "$0")/../lib/common.sh"
results_begin n_grants_negatives "Drill (n): each verify_grants guard fails when broken (superuser, scratch database)"

REMOTE=$(cat <<'EOS'
set -u
PG() { runuser -u postgres -- psql -qAt "$@"; }
cleanup() {
  PG -c "DROP DATABASE IF EXISTS s11_scratch2 WITH (FORCE)" >/dev/null 2>&1
  PG -c "DROP DATABASE IF EXISTS s11_scratch WITH (FORCE)" >/dev/null 2>&1
  PG -c "ALTER ROLE clinic_runtime NOSUPERUSER NOCREATEROLE NOINHERIT" >/dev/null 2>&1
  PG -c "ALTER ROLE clinic_migrator NOCREATEROLE NOCREATEDB" >/dev/null 2>&1
  rm -f /tmp/s11_scratch.env /tmp/s11_err
}
trap cleanup EXIT
cleanup
PG -c "CREATE DATABASE s11_scratch OWNER clinic_migrator TEMPLATE template0" >/dev/null || { echo "FAIL cannot create the scratch database"; exit 0; }
runuser -u postgres -- pg_dump -s clinic | PG -d s11_scratch -q >/dev/null 2>&1
PG -c "REVOKE ALL ON DATABASE s11_scratch FROM PUBLIC" -c "GRANT CONNECT ON DATABASE s11_scratch TO clinic_runtime" >/dev/null
echo 'CLINIC_DB_NAME=s11_scratch' > /tmp/s11_scratch.env; chmod 0644 /tmp/s11_scratch.env
run_verify() {
  systemd-run --quiet --wait --pipe --collect --uid=clinic --gid=clinic \
    --property=EnvironmentFile=/etc/clinic/web.env --property=EnvironmentFile=/tmp/s11_scratch.env \
    --setenv=DJANGO_SETTINGS_MODULE=clinic.settings.production --setenv=PYTHONDONTWRITEBYTECODE=1 \
    --working-directory=/srv/clinic/app /srv/clinic/venv/bin/python manage.py verify_grants --production 2>&1
}
base="$(run_verify)"
if printf '%s\n' "$base" | grep -q "verify_grants: all checks passed"; then
  echo "PASS baseline: verify_grants --production passes on the scratch copy ($(printf '%s\n' "$base" | grep -c '^PASS') checks pass, $(printf '%s\n' "$base" | grep -c '^FAIL') fail)"
else
  echo "FAIL baseline: verify_grants --production does not pass on the scratch copy, so no negative can be judged: $(printf '%s\n' "$base" | grep '^FAIL' | head -3 | tr '\n' ' ' | cut -c1-300)"; exit 0
fi
case_() { # label, fragment of the FAIL line, statement that breaks it, statement that repairs it
  local out back
  if ! PG -d s11_scratch -c "$3" >/dev/null 2>/tmp/s11_err; then
    echo "FAIL $1: the breaking statement did not run: $(tr '\n' ' ' </tmp/s11_err | cut -c1-200)"; PG -d s11_scratch -c "$4" >/dev/null 2>&1; return
  fi
  out="$(run_verify)"
  if printf '%s\n' "$out" | grep -q "^FAIL .*$2"; then
    echo "PASS $1: verify_grants fails: $(printf '%s\n' "$out" | grep "^FAIL .*$2" | head -1 | cut -c1-160)"
  else
    echo "FAIL $1: verify_grants did not fail on '$2' (FAIL lines: $(printf '%s\n' "$out" | grep '^FAIL' | head -2 | tr '\n' ' ' | cut -c1-240))"
  fi
  PG -d s11_scratch -c "$4" >/dev/null 2>&1
  back="$(run_verify)"
  printf '%s\n' "$back" | grep -q "verify_grants: all checks passed" || echo "FAIL $1: after the repair verify_grants still fails: $(printf '%s\n' "$back" | grep '^FAIL' | head -2 | tr '\n' ' ' | cut -c1-200)"
}
case_ "SET on session_replication_role granted to the runtime role" "no SET privilege on session_replication_role" "GRANT SET ON PARAMETER session_replication_role TO clinic_runtime" "REVOKE SET ON PARAMETER session_replication_role FROM clinic_runtime"
case_ "a role setting names session_replication_role" "setting names session_replication_role" "ALTER ROLE clinic_runtime SET session_replication_role = replica" "ALTER ROLE clinic_runtime RESET session_replication_role"
case_ "a database setting makes the session replica" "session_replication_role is origin in this session" "ALTER DATABASE s11_scratch SET session_replication_role = replica" "ALTER DATABASE s11_scratch RESET session_replication_role"
case_ "SET on another parameter (log_statement) granted to PUBLIC (GT-12)" "no parameter privilege" "GRANT SET ON PARAMETER log_statement TO PUBLIC" "REVOKE SET ON PARAMETER log_statement FROM PUBLIC"
case_ "ALTER SYSTEM on a parameter granted to the runtime role (GT-12)" "no parameter privilege" "GRANT ALTER SYSTEM ON PARAMETER work_mem TO clinic_runtime" "REVOKE ALTER SYSTEM ON PARAMETER work_mem FROM clinic_runtime"
case_ "the runtime role gets CREATEROLE" "runtime role clinic_runtime has no SUPERUSER" "ALTER ROLE clinic_runtime CREATEROLE" "ALTER ROLE clinic_runtime NOCREATEROLE"
case_ "the runtime role becomes a superuser" "runtime role clinic_runtime has no SUPERUSER" "ALTER ROLE clinic_runtime SUPERUSER" "ALTER ROLE clinic_runtime NOSUPERUSER"
case_ "the runtime role inherits" "is NOINHERIT and can log in" "ALTER ROLE clinic_runtime INHERIT" "ALTER ROLE clinic_runtime NOINHERIT"
case_ "the migrator gets CREATEROLE" "has no SUPERUSER, CREATEROLE, REPLICATION or BYPASSRLS" "ALTER ROLE clinic_migrator CREATEROLE" "ALTER ROLE clinic_migrator NOCREATEROLE"
case_ "the migrator gets CREATEDB (production)" "has no CREATEDB" "ALTER ROLE clinic_migrator CREATEDB" "ALTER ROLE clinic_migrator NOCREATEDB"
case_ "PUBLIC gets CONNECT on the database (production)" "PUBLIC has no CONNECT" "GRANT CONNECT ON DATABASE s11_scratch TO PUBLIC" "REVOKE CONNECT ON DATABASE s11_scratch FROM PUBLIC"
case_ "a table owned by another role" "are owned by clinic_migrator" "ALTER TABLE clinic_identity_user OWNER TO postgres" "ALTER TABLE clinic_identity_user OWNER TO clinic_migrator"
case_ "default privileges set by another role" "default privileges exist only for" "ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public GRANT SELECT ON TABLES TO clinic_runtime" "ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public REVOKE SELECT ON TABLES FROM clinic_runtime"
case_ "a large object owned by the runtime role (GT-15)" "owns none of these kinds" "DO \$\$ DECLARE o oid; BEGIN o := lo_create(0); EXECUTE format('ALTER LARGE OBJECT %s OWNER TO clinic_runtime', o); END \$\$" "DO \$\$ BEGIN PERFORM lo_unlink(oid) FROM pg_largeobject_metadata WHERE lomowner = 'clinic_runtime'::regrole; END \$\$"
case_ "a database owned by the runtime role (GT-15)" "owns none of these kinds" "CREATE DATABASE s11_scratch2 OWNER clinic_runtime TEMPLATE template0" "DROP DATABASE IF EXISTS s11_scratch2 WITH (FORCE)"
case_ "a SECURITY DEFINER function in another schema (GT-16)" "functions in every non-system schema" "CREATE SCHEMA s11_x AUTHORIZATION clinic_migrator; CREATE FUNCTION s11_x.f() RETURNS int LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS 'select 1'; ALTER FUNCTION s11_x.f() OWNER TO clinic_migrator; REVOKE EXECUTE ON FUNCTION s11_x.f() FROM PUBLIC" "DROP SCHEMA IF EXISTS s11_x CASCADE"
case_ "a PUBLIC-readable table in another schema (GT-14, GT-16)" "PUBLIC holds nothing on any table" "CREATE SCHEMA s11_x AUTHORIZATION clinic_migrator; CREATE TABLE s11_x.t (a int); ALTER TABLE s11_x.t OWNER TO clinic_migrator; GRANT SELECT ON s11_x.t TO PUBLIC" "DROP SCHEMA IF EXISTS s11_x CASCADE"
case_ "a column grant to PUBLIC in another schema (GT-14)" "column-level grant" "CREATE SCHEMA s11_x AUTHORIZATION clinic_migrator; CREATE TABLE s11_x.t (a int); ALTER TABLE s11_x.t OWNER TO clinic_migrator; GRANT SELECT (a) ON s11_x.t TO PUBLIC" "DROP SCHEMA IF EXISTS s11_x CASCADE"
EOS
)
out="$(vm_ssh 'sudo bash -s' <<<"$REMOTE" 2>&1)"
printf '%s\n' "$out" | result_block "Raw output of the scratch-database run:"
npass=0; nfail=0
while IFS= read -r line; do
  case "$line" in
    PASS\ *) result_pass "${line#PASS }"; npass=$((npass + 1)) ;;
    FAIL\ *) result_fail "${line#FAIL }"; nfail=$((nfail + 1)) ;;
  esac
done <<<"$out"
[ "$npass" -ge 19 ] && [ "$nfail" = 0 ] && result_pass "baseline and all 18 negatives behaved ($npass passes, no failures)" || result_fail "expected 19 passes and no failures, got $npass and $nfail"

results_end "As the database superuser, in a scratch copy of the schema (no data), each of the following was done once and verify_grants --production, run as the application's runtime role under the production settings, failed with the matching message, and passed again after the statement was undone: SET on session_replication_role granted; a role setting naming it; a database setting making the session replica; SET on another parameter granted to PUBLIC; ALTER SYSTEM on a parameter granted to the runtime role; CREATEROLE and SUPERUSER on the runtime role; INHERIT on the runtime role; CREATEROLE and CREATEDB on the migrator; CONNECT for PUBLIC; a table owned by another role; default privileges of another role; a large object and a database owned by the runtime role; a SECURITY DEFINER function, a PUBLIC-readable table and a PUBLIC column grant in another schema." \
"That verify_grants notices a change nobody tried (the list is the guards it claims). The checks that ran against the real clinic database were not changed: the scratch copy has the schema and the grants, not the data. Cluster-wide role attributes and parameter grants were changed for a few seconds each on the rig's PostgreSQL and reverted."
