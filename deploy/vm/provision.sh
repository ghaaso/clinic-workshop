#!/usr/bin/env bash
# Provision the staging VM (Debian 12) as a production-like single host. Run as root ON THE VM,
# from /opt/clinic-rig/deploy/vm, with /opt/clinic-rig/provision.env present (written by rig.sh).
# Idempotent: every step checks before it changes. It installs the system; deploy-release.sh puts a
# commit of the application on it. Synthetic rehearsal only: nothing here is a real deployment.
#
# provision.env keys: CLINIC_ALLOWED_HOSTS (comma list), CLINIC_TIME_ZONE, CLINIC_CURRENCY_CODE,
# CLINIC_CURRENCY_EXPONENT, WEB_WORKERS, BACKUP_RECIPIENT (age public key), REPO_BUNDLE_COMMIT, and
# MANAGEMENT_SOURCE (REQUIRED, GT-06: the address block ssh is allowed from, as an IPv4 CIDR, e.g. 203.0.113.7/32 for one
# administrator's fixed address or the clinic LAN's range; the firewall is reset here, so a wrong value locks you out of ssh).
set -euo pipefail
cd "$(dirname "$0")"
FILES="$PWD/files"
# shellcheck disable=SC1091
. /opt/clinic-rig/provision.env

# ---- 0. the management source is validated BEFORE anything is changed (the firewall is reset at the end) --------------------
mgmt="${MANAGEMENT_SOURCE:?MANAGEMENT_SOURCE is required in provision.env: the CIDR ssh is allowed from (the firewall is reset here; there is no default on a real host)}"
# One or several IPv4 CIDRs, comma separated (the rig needs both private blocks Hyper-V's NAT may draw from).
IFS=',' read -ra mgmt_list <<< "$mgmt"
for one in "${mgmt_list[@]}"; do
  if [[ "$one" =~ ^([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})/([0-9]{1,2})$ ]]; then
    for i in 1 2 3 4; do
      [ "${BASH_REMATCH[$i]}" -le 255 ] || { echo "MANAGEMENT_SOURCE has an octet above 255: $one" >&2; exit 1; }
    done
    { [ "${BASH_REMATCH[5]}" -ge 8 ] && [ "${BASH_REMATCH[5]}" -le 32 ]; } || { echo "MANAGEMENT_SOURCE prefix length must be 8 to 32 (a shorter prefix is most of the internet): $one" >&2; exit 1; }
  else
    echo "MANAGEMENT_SOURCE must be IPv4 CIDRs such as 203.0.113.7/32 (comma separated), got: $one" >&2; exit 1
  fi
done

# ---- pins (also recorded in deploy/versions.md) ---------------------------------------------
UV_VERSION="0.13.7"
UV_SHA256="c5221ff41b7892bfc223543883600125f6a47fe845093e0f5bdff4f359196d83"
PG_MAJOR="17"
PG_DB="clinic"; PG_RUNTIME="clinic_runtime"; PG_MIGRATOR="clinic_migrator"

log() { printf '[provision %s] %s\n' "$(date +%H:%M:%S)" "$*"; }
export DEBIAN_FRONTEND=noninteractive

# ---- 1. packages ----------------------------------------------------------------------------
if [ ! -s /etc/apt/keyrings/pgdg.asc ]; then
  log "adding the PostgreSQL apt repository (apt.postgresql.org, PGDG)"
  install -d /etc/apt/keyrings
  curl -fsSL https://www.postgresql.org/media/keys/ACCC4CF8.asc -o /etc/apt/keyrings/pgdg.asc
  echo "deb [signed-by=/etc/apt/keyrings/pgdg.asc] https://apt.postgresql.org/pub/repos/apt bookworm-pgdg main" > /etc/apt/sources.list.d/pgdg.list
fi
apt-get update -qq
apt-get install -y -qq "postgresql-$PG_MAJOR" nginx ufw logrotate age acl sysstat rsync git curl ca-certificates openssl python3 >/dev/null
log "postgresql: $(dpkg-query -W -f='${Version}' "postgresql-$PG_MAJOR"), nginx: $(dpkg-query -W -f='${Version}' nginx), age: $(dpkg-query -W -f='${Version}' age)"

# ---- 2. users, directories ------------------------------------------------------------------
getent group clinic >/dev/null || groupadd --system clinic
id clinic >/dev/null 2>&1 || useradd --system --gid clinic --home-dir /var/lib/clinic --shell /usr/sbin/nologin clinic
install -d -o root -g root -m 0755 /srv/clinic /opt/uv /etc/clinic
install -d -o clinic -g clinic -m 0750 /var/lib/clinic /var/lib/clinic/documents
install -d -o clinic -g clinic -m 0750 /var/log/clinic
install -d -o root -g root -m 0750 /var/backups/clinic /var/backups/clinic/sets
install -d -o root -g root -m 0755 /etc/ssl/clinic

# ---- 3. secrets (generated once, on this VM) ------------------------------------------------
if [ ! -s /etc/clinic/secrets.env ]; then
  umask 077
  gen() { python3 -c 'import secrets; print(secrets.token_urlsafe(int(__import__("sys").argv[1])))' "$1"; }
  {
    echo "DJANGO_SECRET_KEY=$(gen 64)"
    echo "CLINIC_DB_RUNTIME_PASSWORD=$(gen 32)"
    echo "CLINIC_DB_MIGRATOR_PASSWORD=$(gen 32)"
  } > /etc/clinic/secrets.env
  chown root:root /etc/clinic/secrets.env; chmod 0600 /etc/clinic/secrets.env
  log "generated secrets into /etc/clinic/secrets.env (root only)"
fi
# shellcheck disable=SC1091
. /etc/clinic/secrets.env

# ---- 4. PostgreSQL --------------------------------------------------------------------------
conf="/etc/postgresql/$PG_MAJOR/main/conf.d"
install -m 0644 "$FILES/postgres-clinic.conf" "$conf/90-clinic.conf"
systemctl restart "postgresql@$PG_MAJOR-main"
until sudo -u postgres pg_isready -q; do sleep 1; done
# The roles come from the repository's own init script, exactly as the development container runs it
# (docker/postgres/init/10-clinic-roles.sh at the commit being deployed; rig.sh copies it here),
# through the local socket as the database superuser.
roles_script="/opt/clinic-rig/10-clinic-roles.sh"
exists=$(sudo -u postgres psql -Atc "select count(*) from pg_roles where rolname in ('$PG_RUNTIME','$PG_MIGRATOR')")
if [ "$exists" = "0" ]; then
  log "creating the two roles and the database with $roles_script"
  sudo -u postgres env POSTGRES_USER=postgres CLINIC_DB_NAME="$PG_DB" \
    CLINIC_DB_RUNTIME_USER="$PG_RUNTIME" CLINIC_DB_RUNTIME_PASSWORD="$CLINIC_DB_RUNTIME_PASSWORD" \
    CLINIC_DB_MIGRATOR_USER="$PG_MIGRATOR" CLINIC_DB_MIGRATOR_PASSWORD="$CLINIC_DB_MIGRATOR_PASSWORD" \
    sh "$roles_script"
fi
# The init script grants the migrator CREATEDB for local test databases only; "production provisioning
# omits CREATEDB" (its own header). This is that omission (F-S11-1); clinic-audit and
# `verify_grants --production` fail if it is ever missing.
sudo -u postgres psql -qAt -c "ALTER ROLE $PG_MIGRATOR NOCREATEDB"
# The init script also grants the runtime role TEMPORARY on the database. Operations migration 0002 revokes it,
# but a database-level ACL is not carried by a dump, so a restored or freshly provisioned database gets it
# back and 0002 never repeats (F-S11-2). Provisioning revokes it here; the restore script and
# `verify_grants --production` check it again.
sudo -u postgres psql -qAt -c "REVOKE TEMPORARY ON DATABASE $PG_DB FROM PUBLIC, $PG_RUNTIME"

# ---- 5. uv, Python 3.13 (pinned by the repository's .python-version) -------------------------
if [ ! -x /opt/uv/bin/uv ] || ! /opt/uv/bin/uv --version | grep -q "$UV_VERSION"; then
  log "installing uv $UV_VERSION"
  t=$(mktemp -d)
  curl -fsSL "https://github.com/astral-sh/uv/releases/download/$UV_VERSION/uv-x86_64-unknown-linux-gnu.tar.gz" -o "$t/uv.tgz"
  echo "$UV_SHA256  $t/uv.tgz" | sha256sum -c - >/dev/null
  install -d /opt/uv/bin; tar -xzf "$t/uv.tgz" -C "$t" --strip-components=1
  install -m 0755 "$t/uv" "$t/uvx" /opt/uv/bin/; rm -rf "$t"
fi

# ---- 6. environment files and wrappers ------------------------------------------------------
{
  echo "DJANGO_SECRET_KEY=$DJANGO_SECRET_KEY"
  echo "DJANGO_ALLOWED_HOSTS=$CLINIC_ALLOWED_HOSTS"
  echo "CLINIC_TIME_ZONE=$CLINIC_TIME_ZONE"
  echo "CLINIC_CURRENCY_CODE=$CLINIC_CURRENCY_CODE"
  echo "CLINIC_CURRENCY_EXPONENT=$CLINIC_CURRENCY_EXPONENT"
  echo "CLINIC_DOCUMENTS_ROOT=/var/lib/clinic/documents"
  echo "CLINIC_DB_HOST=127.0.0.1"
  echo "CLINIC_DB_PORT=5432"
  echo "CLINIC_DB_NAME=$PG_DB"
  echo "CLINIC_DB_RUNTIME_USER=$PG_RUNTIME"
  echo "CLINIC_DB_RUNTIME_PASSWORD=$CLINIC_DB_RUNTIME_PASSWORD"
} > /etc/clinic/web.env.new
{ cat /etc/clinic/web.env.new
  echo "CLINIC_DB_MIGRATOR_USER=$PG_MIGRATOR"
  echo "CLINIC_DB_MIGRATOR_PASSWORD=$CLINIC_DB_MIGRATOR_PASSWORD"
} > /etc/clinic/migrate.env.new
chown root:clinic /etc/clinic/web.env.new; chmod 0640 /etc/clinic/web.env.new
chown root:root /etc/clinic/migrate.env.new; chmod 0600 /etc/clinic/migrate.env.new
mv /etc/clinic/web.env.new /etc/clinic/web.env; mv /etc/clinic/migrate.env.new /etc/clinic/migrate.env
echo "GUNICORN_WORKERS=${WEB_WORKERS:-2}" > /etc/clinic/gunicorn.env; chmod 0644 /etc/clinic/gunicorn.env
echo "${BACKUP_RECIPIENT:?BACKUP_RECIPIENT (age public key) is required: backups fail closed without it}" > /etc/clinic/backup-recipients.txt
chmod 0644 /etc/clinic/backup-recipients.txt
for f in clinic-manage clinic-python clinic-manage-migrate clinic-backup clinic-restore clinic-verify clinic-health clinic-audit clinic-wipe-db; do
  install -m 0755 "$FILES/$f" "/usr/local/sbin/$f"
done
ln -sf /usr/local/sbin/clinic-manage /usr/local/bin/clinic-manage
ln -sf /usr/local/sbin/clinic-python /usr/local/bin/clinic-python
ln -sf /usr/local/sbin/clinic-manage-migrate /usr/local/bin/clinic-manage-migrate

# ---- 7. TLS (self-signed; subject alternative names from the allowed hosts) ------------------
san=""
IFS=',' read -ra hosts <<< "$CLINIC_ALLOWED_HOSTS"
for h in "${hosts[@]}"; do
  h="${h// /}"; [ -n "$h" ] || continue
  if [[ "$h" =~ ^[0-9.]+$ ]]; then san="$san,IP:$h"; else san="$san,DNS:$h"; fi
done
san="${san#,}"
want="$(printf '%s' "$san" | sha256sum | cut -c1-16)"
if [ ! -s /etc/ssl/clinic/clinic.crt ] || [ "$(cat /etc/ssl/clinic/san.sha 2>/dev/null)" != "$want" ]; then
  log "generating a self-signed certificate (SAN: $san), 365 days"
  openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 365 \
    -keyout /etc/ssl/clinic/clinic.key -out /etc/ssl/clinic/clinic.crt \
    -subj "/O=Clinic staging rig (synthetic)/CN=$(hostname)" -addext "subjectAltName=$san" 2>/dev/null
  chmod 0600 /etc/ssl/clinic/clinic.key; chmod 0644 /etc/ssl/clinic/clinic.crt
  echo "$want" > /etc/ssl/clinic/san.sha
fi

# ---- 8. nginx, systemd units, timers, logs --------------------------------------------------
rm -f /etc/nginx/sites-enabled/default
install -m 0644 "$FILES/nginx-clinic-log.conf" /etc/nginx/conf.d/clinic-log.conf
install -m 0644 "$FILES/nginx-clinic.conf" /etc/nginx/sites-available/clinic
install -d -m 0755 /etc/nginx/snippets /var/lib/clinic-heartbeat
install -m 0644 "$FILES/clinic-proxy.conf" /etc/nginx/snippets/clinic-proxy.conf
# Health/backup heartbeat path: holds a random token generated once; the token file is root-only.
if [ ! -s /etc/clinic/heartbeat.token ]; then
  python3 -c 'import secrets; print(secrets.token_urlsafe(24))' > /etc/clinic/heartbeat.token; chmod 0600 /etc/clinic/heartbeat.token
fi
cat > /etc/nginx/snippets/clinic-heartbeat.conf <<NGX
location = /heartbeat/$(cat /etc/clinic/heartbeat.token)/health.json {
    alias /var/lib/clinic-heartbeat/health.json;
    default_type application/json;
    add_header Cache-Control "no-store" always;
    access_log off;   # the token is part of the URI: never write it to the access log
}
NGX
chmod 0640 /etc/nginx/snippets/clinic-heartbeat.conf
ln -sf /etc/nginx/sites-available/clinic /etc/nginx/sites-enabled/clinic
sed -i 's/^\(\s*\)# server_tokens off;/\1server_tokens off;/' /etc/nginx/nginx.conf
for u in clinic-web.service clinic-web.socket clinic-backup.service clinic-backup.timer clinic-cleanup.service clinic-cleanup.timer clinic-health.service clinic-health.timer; do
  install -m 0644 "$FILES/$u" "/etc/systemd/system/$u"
done
install -m 0644 "$FILES/clinic-tmpfiles.conf" /etc/tmpfiles.d/clinic.conf
systemd-tmpfiles --create /etc/tmpfiles.d/clinic.conf
install -m 0644 "$FILES/logrotate-clinic" /etc/logrotate.d/clinic
install -m 0644 "$FILES/logrotate-nginx" /etc/logrotate.d/nginx
install -d /etc/systemd/journald.conf.d
install -m 0644 "$FILES/journald-clinic.conf" /etc/systemd/journald.conf.d/clinic.conf
systemctl daemon-reload
systemctl restart systemd-journald
nginx -t
# The web socket is NOT enabled here: deploy-release.sh enables it after the health check and the audit have passed. Provisioning
# a host again (the runbook says to, after refreshing the scripts) must not undo the fail-closed state of a failed release.
systemctl enable nginx clinic-backup.timer clinic-cleanup.timer clinic-health.timer >/dev/null 2>&1
systemctl reload nginx 2>/dev/null || systemctl restart nginx

# systemd-resolved listens for LLMNR (5355) on all interfaces by default; the VM needs neither it nor mDNS.
install -d /etc/systemd/resolved.conf.d
printf '[Resolve]\nLLMNR=no\nMulticastDNS=no\n' > /etc/systemd/resolved.conf.d/clinic.conf
systemctl restart systemd-resolved 2>/dev/null || true

# ---- 9. firewall: 443 open; ssh only from the Hyper-V host-only subnet -----------------------
# On the rig the value is 172.16.0.0/12: the Default Switch gets a new /20 inside that block at every boot of the PC, so the
# rule names the whole private block Hyper-V NAT draws from (a rule for one /20 locked the rig out after the PC rebooted); the VM is
# on the NAT switch only and nothing outside the PC routes to it. On a real host the administrator's own address or range goes here.
subnet="$mgmt"
# A well-formed but wrong range would lock the administrator out at the next login while this session (kept by ufw as established)
# carries on, so the present ssh sessions' peers must be inside it. No ssh session at all (a console) is not checked.
peers="$(ss -Hnt state established '( sport = :22 )' 2>/dev/null | awk '{print $4}' | tr '\n' ' ')"
if [ -n "${peers// /}" ] && [ "${MANAGEMENT_SOURCE_CONFIRMED:-}" != yes ]; then
  python3 - "$subnet" $peers <<'PY' || { echo "refusing: none of the present ssh sessions comes from MANAGEMENT_SOURCE ($subnet; sessions from: $peers). Keep this session open, fix the value, or set MANAGEMENT_SOURCE_CONFIRMED=yes in provision.env if you are sure." >&2; exit 1; }
import ipaddress, sys
nets = [ipaddress.ip_network(n, strict=False) for n in sys.argv[1].split(',')]
def peer(text):
    address = ipaddress.ip_address(text.rsplit(':', 1)[0].strip('[]'))
    return address.ipv4_mapped or address if address.version == 6 else address
# management is IPv4-only: a session from a pure IPv6 address is not inside the range and the check fails closed
sys.exit(0 if any(peer(p) in n for p in sys.argv[2:] if p for n in nets) else 1)
PY
fi
ufw --force reset >/dev/null
ufw default deny incoming >/dev/null; ufw default allow outgoing >/dev/null
ufw allow 443/tcp >/dev/null
for one in "${mgmt_list[@]}"; do ufw allow from "$one" to any port 22 proto tcp >/dev/null; done   # management from MANAGEMENT_SOURCE only
ufw --force enable >/dev/null
log "firewall: $(ufw status | tr '\n' ';' | cut -c1-200)"

# ---- 10. posture check (fails provisioning if a mode, owner, role attribute or listener is wrong) -----
/usr/local/sbin/clinic-audit || { echo "clinic-audit failed; see FAIL lines above" >&2; exit 1; }

# ---- 11. record what is installed -----------------------------------------------------------
{
  echo "provisioned_at=$(date -u +%FT%TZ)"
  echo "os=$(. /etc/os-release; echo "$PRETTY_NAME")"; echo "kernel=$(uname -r)"
  echo "postgresql=$(dpkg-query -W -f='${Version}' "postgresql-$PG_MAJOR")"
  echo "nginx=$(dpkg-query -W -f='${Version}' nginx)"; echo "age=$(dpkg-query -W -f='${Version}' age)"
  echo "uv=$(/opt/uv/bin/uv --version)"; echo "ufw=$(dpkg-query -W -f='${Version}' ufw)"
} > /var/lib/clinic/provisioned.txt
log "provisioned"
