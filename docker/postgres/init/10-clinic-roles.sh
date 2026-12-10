#!/bin/sh
# Runs once, on first start of an empty data volume, as the container's admin role.
# Creates the two application roles and the database owned by the migrator (S00):
#   migrator: owns the database and schema, runs migrations; CREATEDB only for local test
#             databases (production provisioning omits CREATEDB).
#   runtime:  connects and gets table DML through the bootstrap migration's default
#             privileges; no DDL, no superuser, no role or database creation.
set -eu
: "${CLINIC_DB_NAME:?}" "${CLINIC_DB_RUNTIME_USER:?}" "${CLINIC_DB_RUNTIME_PASSWORD:?}"
: "${CLINIC_DB_MIGRATOR_USER:?}" "${CLINIC_DB_MIGRATOR_PASSWORD:?}"

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres \
  -v db="$CLINIC_DB_NAME" \
  -v runtime="$CLINIC_DB_RUNTIME_USER" -v runtime_pw="$CLINIC_DB_RUNTIME_PASSWORD" \
  -v migrator="$CLINIC_DB_MIGRATOR_USER" -v migrator_pw="$CLINIC_DB_MIGRATOR_PASSWORD" <<'SQL'
CREATE ROLE :"migrator" LOGIN CREATEDB NOSUPERUSER NOCREATEROLE NOREPLICATION PASSWORD :'migrator_pw';
CREATE ROLE :"runtime" LOGIN NOCREATEDB NOSUPERUSER NOCREATEROLE NOREPLICATION NOINHERIT PASSWORD :'runtime_pw';
CREATE DATABASE :"db" OWNER :"migrator" ENCODING 'UTF8' TEMPLATE template0;
REVOKE ALL ON DATABASE :"db" FROM PUBLIC;
GRANT CONNECT, TEMPORARY ON DATABASE :"db" TO :"runtime";
SQL
