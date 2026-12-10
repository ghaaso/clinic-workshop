#!/usr/bin/env bash
# Drill (a): first deploy from a fresh clone onto a clean machine (T15 second-maintainer rehearsal).
#   deploy/drills/a_first_deploy.sh [commit]     (default: HEAD)
# Destroys any VM of the rig's name, creates a new one from the base image (a clean machine), provisions
# it, deploys the commit from a git bundle into a fresh `git init` + fetch on the VM, seeds the small
# synthetic world, and then checks that what runs is really the fail-closed production configuration.
set -uo pipefail
. "$(dirname "$0")/../lib/common.sh"
RIG="$RIG_DEPLOY/host/rig.sh"
COMMIT="${1:-HEAD}"
results_begin a_first_deploy "Drill (a): first deploy on a clean machine${A_REUSE:+ (checks only: A_REUSE=1)}"

t_start=$(date +%s)
phase_start=$t_start
mark() { local now; now=$(date +%s); result_info "phase '$1' took $((now - phase_start)) s (elapsed $((now - t_start)) s)"; phase_start=$now; }

if [ "${A_REUSE:-0}" = 1 ]; then
  # A_REUSE=1: do not create or provision anything; run the checks against the VM that already exists.
  # The "clean machine" half of this drill (T15, second-maintainer rehearsal) is then NOT exercised.
  result_info "A_REUSE=1: checks run against the existing VM; no fresh machine was created by this run, so the clean-machine first deploy is not demonstrated by this results file"
  result_info "VM uptime: $(vm_ssh 'uptime -p'); release: $(vm_ssh 'sudo cat /var/lib/clinic/release.txt | tr "
" " "')"
else
if [ "${A_SKIP_UP:-0}" = 1 ]; then
  # The VM was created moments before by an earlier `rig.sh up` whose wrapper wrongly reported failure
  # (Invoke-Elevated counted a suppressed Remove-Item error); wait for it instead of recreating it.
  result_info "A_SKIP_UP=1: the fresh VM was created by the immediately preceding rig.sh up (created clinic-staging, 2 vCPU, 2048 MB, 20 GB); this run waits for it to finish first boot"
  wait_ssh 600 && vm_ssh 'cloud-init status --wait >/dev/null 2>&1 || true; test -e /var/lib/cloud/rig-seed-done' || { result_fail "the fresh VM did not finish first boot"; results_end "-" "-"; exit 1; }
else
  bash "$RIG" up >&2 || { result_fail "rig.sh up (create the VM) failed"; results_end "-" "-"; exit 1; }
fi
mark "create VM and first boot (cloud-init)"
bash "$RIG" provision "$COMMIT" >"$RIG_HOME/last-provision.log" 2>&1 \
  && result_pass "provision + deploy of $COMMIT finished" || { result_fail "provision failed (log: last-provision.log)"; tail -30 "$RIG_HOME/last-provision.log" | result_block "Last provision output:"; results_end "-" "-"; exit 1; }
mark "provision and deploy"
grep -E "^\[(provision|release)" "$RIG_HOME/last-provision.log" | result_block "Provision and release phases:"
bash "$RIG" seed identity,catalogue,purchasing,stock,issues,finance small >"$RIG_HOME/last-seed.log" 2>&1 \
  && result_pass "synthetic world seeded" || result_fail "seed failed (see last-seed.log)"
tail -5 "$RIG_HOME/last-seed.log" | result_block "Seed output (tail):"
mark "seed"
result_info "total from nothing to a seeded, running application: $(( $(date +%s) - t_start )) s"

fi

# ---- what is actually running --------------------------------------------------------------
vm_ssh 'sudo systemctl show clinic-web.service -p Environment -p User -p ExecStart | cut -c1-300' | result_block "clinic-web.service:"
if vm_ssh 'sudo systemctl show clinic-web.service -p Environment' | grep -q 'DJANGO_SETTINGS_MODULE=clinic.settings.production'; then
  result_pass "gunicorn unit sets DJANGO_SETTINGS_MODULE=clinic.settings.production (not dev, not test)"
else result_fail "gunicorn does not run clinic.settings.production"; fi
pid=$(vm_ssh 'systemctl show -p MainPID --value clinic-web.service')
# Read /proc/<pid>/environ with sudo cat: a redirect inside the remote command runs as the rig user, is refused,
# and an empty result must never read as 'no migrator credentials' (review finding).
web_environ="$(vm_ssh "sudo cat /proc/$pid/environ" | tr '\000' '\012')"
if ! grep -q "^DJANGO_SETTINGS_MODULE=" <<<"$web_environ"; then
  result_fail "could not read the web process environment (pid $pid)"
elif grep -qE "^CLINIC_DB_MIGRATOR_(USER|PASSWORD)=" <<<"$web_environ"; then
  result_fail "the running web process has the migrator credentials in its environment"
else result_pass "running web process (pid $pid): environment read ($(grep -c . <<<"$web_environ") variables), no migrator credentials; runtime role only"; fi
grep -E '^(DJANGO|CLINIC)' <<<"$web_environ" | sed -E 's/(PASSWORD|SECRET_KEY)=.*/=<redacted>/' | result_block "Web process environment (secrets redacted):"
vm_ssh "ps -o user= -p $pid" | grep -qx clinic && result_pass "web process runs as the unprivileged clinic user" || result_fail "web process user is not clinic"
vm_ssh 'sudo -u clinic cat /etc/clinic/migrate.env' >/dev/null 2>&1 && result_fail "the clinic user can read migrate.env" || result_pass "the clinic user cannot read migrate.env"
vm_ssh "sudo -u clinic python3 -c \"import os; print(os.access('/srv/clinic/app/manage.py', os.W_OK))\"" | grep -q False \
  && result_pass "application code tree is not writable by the web user" || result_fail "web user can write the code tree"

# ---- no development fallback: the settings refuse bad environments --------------------------
refuse() { # label, env assignments...
  local label="$1"; shift
  local assigns=""; [ $# -gt 0 ] && assigns="$(printf '%q ' "$@")"
  local out; out=$(vm_ssh "sudo -u clinic env -i PATH=/usr/bin $assigns DJANGO_SETTINGS_MODULE=clinic.settings.production PYTHONPATH=/srv/clinic/app/src /srv/clinic/venv/bin/python -c 'import django; django.setup()' 2>&1 | tail -40")
  if grep -q "refused to start" <<<"$out"; then result_pass "production settings refuse: $label"; else result_fail "production settings did NOT refuse: $label"; fi
  printf '%s\n' "$out" | result_block "$label ->"
}
refuse "empty environment (no secret, hosts, database, documents root)"
web_env=$(vm_ssh 'sudo cat /etc/clinic/web.env' | grep -v SECRET_KEY | tr '\n' ' ')
refuse "placeholder secret key" DJANGO_SECRET_KEY=change-me-change-me-change-me-change-me-1234567890 $web_env
refuse "UTC time zone and synthetic LCU currency" DJANGO_SECRET_KEY="$(vm_ssh 'sudo grep ^DJANGO_SECRET_KEY /etc/clinic/web.env | cut -d= -f2')" $(echo "$web_env" | sed 's/CLINIC_TIME_ZONE=[^ ]*/CLINIC_TIME_ZONE=UTC/; s/CLINIC_CURRENCY_CODE=[^ ]*/CLINIC_CURRENCY_CODE=LCU/')
refuse "migrator credentials present in the web environment" DJANGO_SECRET_KEY="$(vm_ssh 'sudo grep ^DJANGO_SECRET_KEY /etc/clinic/web.env | cut -d= -f2')" $web_env CLINIC_DB_MIGRATOR_USER=clinic_migrator CLINIC_DB_MIGRATOR_PASSWORD=x

# ---- roles and database ----------------------------------------------------------------------
vm_ssh "sudo -u postgres psql -d clinic -Atc \"select rolname, rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolinherit, rolcanlogin from pg_roles where rolname like 'clinic_%' order by 1\"" | result_block "Roles (name|super|createdb|createrole|replication|inherit|login):"
vm_ssh "sudo -u postgres psql -Atc \"select datname, pg_get_userbyid(datdba) from pg_database where datname='clinic'\"" | grep -q 'clinic|clinic_migrator' \
  && result_pass "database clinic is owned by clinic_migrator" || result_fail "database owner is not clinic_migrator"
vm_ssh "sudo -u postgres psql -Atc \"select rolcreatedb from pg_roles where rolname='clinic_migrator'\"" | grep -qx f \
  && result_pass "clinic_migrator has no CREATEDB (production provisioning)" || result_fail "clinic_migrator has CREATEDB"
vm_ssh "ss -ltn | awk 'NR>1 {print \$4}' | sort" | result_block "Listening sockets inside the VM:"
if vm_ssh "ss -ltn | awk 'NR>1 {print \$4}'" | grep -E ':5432$' | grep -qv '^127\.0\.0\.1:'; then
  result_fail "PostgreSQL listens beyond loopback"
else
  result_pass "PostgreSQL listens on loopback only (no 5432 listener other than 127.0.0.1)"
fi
vm_ssh "ss -ltn | awk 'NR>1 {print \$4}'" | grep -vE '^(127\.|\[::1\])' | sort | tr '\n' ' ' | info_from "listeners beyond loopback (the firewall admits only 443, and 22 from the host-only subnet)"
vm_ssh 'sudo ufw status verbose' | result_block "Firewall:"
ip=$(vm_ip)
# From the PC: only 443 should answer.
for port in 443 80 5432 8000 22; do
  if timeout 3 bash -c "exec 3<>/dev/tcp/$ip/$port" 2>/dev/null; then
    if [ "$port" = 443 ]; then result_pass "port 443 reachable from the PC"
    elif [ "$port" = 22 ]; then result_info "port 22 reachable from the PC: the management path, admitted by ufw only from the Hyper-V host-only subnet"
    else result_fail "port $port reachable from the PC"; fi
  else
    if [ "$port" = 443 ]; then result_fail "443 not reachable from the PC"
    elif [ "$port" = 22 ]; then result_info "port 22 closed to the PC"
    else result_pass "port $port closed to the PC"; fi
  fi
done
code=$(curl -ks -o /dev/null -w '%{http_code}' "https://$ip/login/"); [ "$code" = 200 ] && result_pass "GET https://$ip/login/ -> 200 from the PC" || result_fail "GET /login/ -> $code"
cat "$RIG_HOME/vms/versions-$RIG_VM_NAME.txt" 2>/dev/null
vm_ssh 'cat /var/lib/clinic/provisioned.txt; cat /var/lib/clinic/release.txt; /srv/clinic/venv/bin/python --version; /srv/clinic/venv/bin/pip --version 2>/dev/null; /srv/clinic/venv/bin/python -c "import django, gunicorn, psycopg; print(\"django\", django.__version__, \"gunicorn\", gunicorn.__version__, \"psycopg\", psycopg.__version__)"; free -m | sed -n 1,2p; df -h / | tail -1' | result_block "Versions installed and host sizing:"
vm_ssh 'sudo systemctl is-enabled clinic-backup.timer clinic-cleanup.timer nginx clinic-web.socket | paste -sd" "; systemctl list-timers --no-pager | grep clinic' | result_block "Enabled units and timers:"
for t in clinic-backup.timer clinic-cleanup.timer; do
  vm_ssh "systemctl is-active $t" | grep -qx active && result_pass "$t is active (will fire on schedule)" || result_fail "$t is not active: no scheduled backup or cleanup would run"
done

results_end "A fresh Debian 12 machine, created by script from the pinned cloud image, can be provisioned and given the application at a stated commit with no manual step beyond the commands; the web process runs the fail-closed production settings as an unprivileged user with the runtime database role only, the migrator runs only as a separate one-off process, bad environments are refused, PostgreSQL is loopback only and the PC reaches the VM on 443 only." \
"That a second maintainer can follow the written runbook (the scripts were written by the same session that ran them; the development guide for this environment does not exist yet). The VM is not a hosted provider: its network, disk and CPU differ from the real quote. Nothing about TLS beyond a self-signed certificate. The synthetic world is small."
