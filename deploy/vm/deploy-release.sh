#!/usr/bin/env bash
# Put one commit of the application on the (already provisioned) VM as a VERSIONED RELEASE. Run as root ON THE VM.
#   deploy-release.sh <full-commit-sha> [--no-start] [--no-migrate]
# Layout (S11): /srv/clinic/releases/<sha12>/ holds one complete release (source from `git archive`, its own
# locked virtual environment in .venv, collected static files in var/static, a RELEASE file). /srv/clinic/app and
# /srv/clinic/venv are symlinks to the current release, switched atomically; every unit, wrapper and the proxy
# keep using those two paths. Two releases are kept (the current and the previous), as operations-and-costs.md
# asks ("retain two release artifacts"); older ones are pruned after a healthy deploy.
# Order, as the release procedure in operations-and-costs.md:
#   build the release beside the running one (nothing stops yet) -> take a PRE-RELEASE recovery set (the
#   restore boundary for a migration that cannot be undone) -> stop socket and
#   web -> switch -> migrate as the migrator in a separate one-off process -> collectstatic -> deploy checks
#   -> start -> health check -> posture and grant audit -> record.
# --no-migrate: build, switch and collect static files only, then stop (the restore drill restores a database
# that already carries the schema, so nothing may migrate or start before the restore).
# Reads the git bundle the host copied to /tmp/clinic.bundle (refs/rig/*). Phase timings go to stdout and
# /var/lib/clinic/release.txt; every deploy appends one line to /var/lib/clinic/releases.log.
set -euo pipefail
sha="${1:?commit sha}"; shift || true
flags=" $* "
ROOT=/srv/clinic
REL="$ROOT/releases/${sha:0:12}"
export UV_PYTHON_INSTALL_DIR=/opt/uv/python UV_CACHE_DIR=/opt/uv/cache
UV=/opt/uv/bin/uv
# release.txt (one atomic writer), the migration marker and the failure-state list live in one shared file (GV-04)
# shellcheck source=files/release_state.sh
. "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/files/release_state.sh"
t0=$(date +%s); phase_t=$t0; phase_name=start
phase() { local now; now=$(date +%s); phase_name="$1"; printf '[release +%ss] %s (previous phase %ss)\n' "$((now - t0))" "$1" "$((now - phase_t))"; phase_t=$now; }
# GT-03: once the application has been stopped, EVERY way out other than success leaves the web socket DISABLED (a stopped
# but enabled socket is started again by a reboot, which would serve whatever code and schema are there) and web stopped;
# the socket is enabled only after the health check AND the audit have passed (a script that dies unclean between the two,
# a kill or a power loss, therefore leaves it disabled). The backup timer is started again so a failed deploy does not silently
# stop the backups (GT-04); the cleanup timer is stopped AND disabled until the cause is fixed (an enabled timer would come back
# at the next boot and run new code against a part-migrated schema).
stopped=0
stop_serving() {
  stopped=1
  systemctl disable --now clinic-backup.timer clinic-cleanup.timer >/dev/null 2>&1 || true   # disabled: after --no-migrate a reboot must not back up the old state again
  systemctl disable --now clinic-web.socket >/dev/null 2>&1 || true
  systemctl stop clinic-web.service 2>/dev/null || true
  # A backup the timer started before this point may still be running: wait for it (at most ten minutes), so that its manifest
  # cannot record the new release and the new migrations for a dump taken before them.
  flock -w 600 /run/lock/clinic-backup.lock true || echo "WARNING: a backup was still running after ten minutes" >&2
}
fail_closed() {
  local rc=$?
  if [ "$rc" != 0 ] && [ "$stopped" = 1 ]; then
    systemctl disable --now clinic-web.socket >/dev/null 2>&1 || true
    systemctl stop clinic-web.service >/dev/null 2>&1 || true
    if [[ "$flags" != *" --no-migrate "* ]]; then systemctl enable --now clinic-backup.timer >/dev/null 2>&1 || true; fi   # a failed --no-migrate (the restore boundary) must not turn backups on
    set_state switching failed-not-serving || true
    echo "DEPLOY FAILED during '$phase_name': the web socket is DISABLED and web is stopped (a reboot will not serve mismatched code); the backup timer was started again, the cleanup timer stays stopped and disabled. Fix the cause and run deploy-release.sh again, or rollback-release.sh previous." >&2
  fi
}
trap fail_closed EXIT
# Every record this script writes goes through write_release_txt (temporary file, sync, rename): see files/release_state.sh.
record_ok() { # the success record (no state word)
  printf 'commit=%s\ndeployed_at=%s\nseconds=%s\nprevious=%s\n' "$sha" "$(date -u +%FT%TZ)" "$(( $(date +%s) - t0 ))" "$(basename "${previous:-none}")" | write_release_txt
}
record_state() { # record_state <state>
  printf 'commit=%s\ndeployed_at=%s\nstate=%s\nprevious=%s\n' "$sha" "$(date -u +%FT%TZ)" "$1" "$(basename "${previous:-none}")" | write_release_txt
}
switch_to() { # atomic symlink switch of /srv/clinic/app and /srv/clinic/venv
  ln -sfn "$1" "$ROOT/app.new" && mv -T "$ROOT/app.new" "$ROOT/app"
  ln -sfn "$1/.venv" "$ROOT/venv.new" && mv -T "$ROOT/venv.new" "$ROOT/venv"
}

# ---- 0. layout migration: the rig's first layout had real directories at /srv/clinic/app and /venv ----------
install -d -m 0755 "$ROOT/releases"
for d in app venv; do
  if [ -e "$ROOT/$d" ] && [ ! -L "$ROOT/$d" ]; then
    stop_serving
    rm -rf "$ROOT/legacy-$d"; mv "$ROOT/$d" "$ROOT/legacy-$d"
  fi
done
previous=""
[ -L "$ROOT/app" ] && previous="$(readlink -f "$ROOT/app")"
# Redeploying the commit that is already current must not make "previous" the same release (GS-17): keep the one
# recorded by the deploy that made it current.
if [ -n "$previous" ] && [ "$(basename "$previous")" = "$(basename "$REL")" ]; then
  recorded="$(rel_field previous)"
  if [ -n "$recorded" ] && [ "$recorded" != none ]; then previous="$ROOT/releases/$recorded"; else previous=""; fi
fi

# GU-01: when the last attempt failed or died, the symlink points at the FAILED release. The release that served before it is the
# recorded `previous` (kept through the retry, whether the same commit or a fixed new one).
last_state="$(rel_field state)"
after_failure=0
if is_failure_state "$last_state"; then
  after_failure=1
  recorded="$(rel_field previous)"
  if [ -n "$recorded" ] && [ "$recorded" != none ] && [ "$recorded" != "$(basename "$REL")" ] && [ -f "$ROOT/releases/$recorded/RELEASE" ]; then previous="$ROOT/releases/$recorded"; else previous=""; fi
  echo "the last attempt ended '$last_state': the release before it, $(basename "${previous:-none}"), stays the previous release" >&2
fi
# The restore boundary is decided by the database, not by the state word alone: once a migration may have run since the protected set was
# taken (the DIRTY marker) AND the last attempt did not end with a release that served, no new pre-release set is taken of a possibly
# half-migrated database, and the protected set stays (GU-01). A marker is DISCARDED only next to a state that served: a success record
# (the record exists and has no state word) or a rollback that passed its audit; there it is what a crash in the short window before the
# script removed it leaves (GV-01, GV-03). Next to any other state (checked-out-not-migrated, the --no-migrate checkout that begins the
# restore path, included) or with no record at all, it is believed.
skip_set=0; warn_unprotected=0; marker_stale=0
{ [ -f "$RELEASE_TXT" ] && { [ -z "$last_state" ] || [[ "$last_state" == rolled-back-from-* ]]; }; } && marker_stale=1
protected="$(tr -d '\r ' 2>/dev/null < /var/backups/clinic/PROTECTED-SET | head -n 1 || true)"
if [ -e "$DIRTY" ]; then
  if [ "$marker_stale" = 1 ]; then
    rm -f "$DIRTY"
    echo "a stale migration marker was found after '${last_state:-a successful deploy}' (a state that served): ignored and removed; a new pre-release set is taken as usual" >&2
  elif [ -n "$protected" ] && [ -f "/var/backups/clinic/sets/$(basename "$protected")" ]; then
    skip_set=1
    echo "a migration may have run since the protected recovery set ($protected) was taken: no new pre-release set is taken, and that set stays the restore boundary" >&2
  else
    warn_unprotected=1   # said below, only if a set is really taken
  fi
fi

# ---- 1. build the release (the running release keeps serving) ----------------------------------------------
if [ ! -f "$REL/RELEASE" ]; then
  # GT-07: the bundle is needed only for a release that is not on the host yet; a release already built is reused without it
  phase "fetch $sha into the bare repository"
  [ -d "$ROOT/repo.git" ] || git init -q --bare "$ROOT/repo.git"
  git --git-dir="$ROOT/repo.git" fetch -q /tmp/clinic.bundle 'refs/rig/*:refs/rig/*' || { echo "no usable /tmp/clinic.bundle (needed because release ${sha:0:12} is not on this host; kept: $(ls "$ROOT/releases" 2>/dev/null | paste -sd' '))" >&2; exit 1; }
  git --git-dir="$ROOT/repo.git" cat-file -e "$sha^{commit}" || { echo "commit $sha is not in the bundle" >&2; exit 1; }
  phase "export $sha to $REL"
  rm -rf "$REL.partial" "$REL"; install -d -m 0755 "$REL"
  git --git-dir="$ROOT/repo.git" archive "$sha" | tar -x -C "$REL"
  phase "uv sync --locked (Python $(cat "$REL/.python-version")) into the release's own .venv"
  # A virtual environment is not relocatable, so it is built at its final path.
  (cd "$REL" && UV_PROJECT_ENVIRONMENT="$REL/.venv" "$UV" sync --locked --no-dev --quiet)
  echo "$sha" > "$REL/RELEASE"    # written last: a release without RELEASE is incomplete and is rebuilt
  chmod -R a+rX "$REL"
else
  phase "release $REL already built; reusing it"
fi

# ---- 2. pre-release recovery set --------------------------------------------------------------------------
# A recovery set is taken before every release that replaces a running one: it is the restore boundary if a
# migration cannot be undone (operations-and-costs.md: "confirm backup and free disk"). It costs about a second
# on the rig's data volume; the same set is what rollback-release.sh points at when a rollback is refused.
before=""
has_schema="$(runuser -u postgres -- psql -d clinic -Atc "select to_regclass('public.django_migrations') is not null" 2>/dev/null || echo f)"
if [[ "$flags" != *" --no-migrate "* ]] && [ "$skip_set" != 1 ] && [ -n "$previous" ] && [ "$has_schema" = t ] && [ "$(basename "$previous")" != "$(basename "$REL")" ]; then
  phase "pre-release recovery set (the restore boundary)"
  [ "$warn_unprotected" != 1 ] || echo "WARNING: a migration may have run and no protected recovery set exists: this set is of a possibly half-migrated database, and is taken now and protected" >&2
  /usr/local/sbin/clinic-backup
  # This set is the restore boundary: the retention of later backups must not delete it (a failed release, reboots and eight
  # three-hourly backups would otherwise do so within a day). One set is protected at a time: the newest pre-release set.
  set_ts="$(sed -n 's/.*"last_complete_set":"\([^"]*\)".*/\1/p' /var/lib/clinic/last-backup.json)"
  [ -n "$set_ts" ] && [ -f "/var/backups/clinic/sets/$set_ts.tar.age" ] || { echo "the backup did not report a complete set; not continuing" >&2; exit 1; }
  echo "$set_ts.tar.age" > /var/backups/clinic/PROTECTED-SET
  before="$(runuser -u postgres -- psql -d clinic -Atc 'select count(*) from django_migrations')"
fi

# ---- 3. stop, switch, migrate, collect, check, start ----------------------------------------------------
phase "stop the backup and cleanup timers, disable the socket and stop web (a request must not start old or new code mid-migration, and a reboot must not either)"
stop_serving
# GS-16: record the previous release BEFORE the switch, so a failed deploy leaves "previous" pointing at the release that
# was serving, which is exactly where rollback-release.sh looks.
record_state switching
phase "switch /srv/clinic/app and /srv/clinic/venv to $REL"
switch_to "$REL"

collect_static() {
  # as the clinic user (GS-32), not as root with the web environment exported
  install -d -o clinic -g clinic -m 0755 "$REL/var" "$REL/var/static"
  runuser -u clinic -- bash -c 'set -o pipefail; set -a; . /etc/clinic/web.env; set +a; cd "$1" && DJANGO_SETTINGS_MODULE=clinic.settings.production PYTHONPATH="$1/src" PYTHONDONTWRITEBYTECODE=1 "$2/bin/python" manage.py collectstatic --noinput | tail -1' _ "$ROOT/app" "$ROOT/venv"
  chmod -R a+rX "$REL/var/static"
}

if [[ "$flags" == *" --no-migrate "* ]]; then
  phase "collectstatic only (--no-migrate)"
  collect_static
  record_state checked-out-not-migrated
  echo "checked out $sha (not migrated, not started; the web socket stays disabled and the backup and cleanup timers stopped until clinic-restore or a deploy starts them)"; exit 0
fi

phase "migrate as the migrator (separate one-off process, production_migrate settings)"
touch "$DIRTY"; sync "$DIRTY" "$(dirname "$DIRTY")"   # from here the database may differ from what the protected recovery set holds
if ! /usr/local/sbin/clinic-manage-migrate migrate --database migrator --noinput; then
  echo "MIGRATION FAILED. The web socket is disabled, the web process is stopped and /srv/clinic/app already points at $REL." >&2
  echo "Read docs/application/operations-runbook.md, 'A migration failed': do not roll back blindly; the database may be part-way." >&2
  exit 1
fi
phase "collectstatic"
collect_static
phase "django check --deploy (production settings, fail on any warning)"
/usr/local/sbin/clinic-manage check --deploy --fail-level WARNING

if [[ "$flags" == *" --no-start "* ]]; then
  # GV-02: no bare start is offered. Starting the socket by hand would serve a release that no health check, audit or record vouches for,
  # while release.txt still says migrated-not-started and the migration marker stays; the next deploy would then keep the wrong
  # `previous` and prune the release that served. The way to start is this script again, with the same commit and without the flag.
  echo "--no-start: the release is migrated and checked but NOT started; the web socket stays disabled and the backup and cleanup timers stopped. To start it run this script again with the same commit and without --no-start (it reuses this release and the recorded previous release, migrates nothing new, starts, health-checks, audits and records). Do not start the socket by hand." >&2
else
  phase "start web (workers: $(cat /etc/clinic/gunicorn.env))"
  systemctl restart clinic-web.socket
  systemctl restart clinic-web.service
  first_host="$(grep '^DJANGO_ALLOWED_HOSTS=' /etc/clinic/web.env | cut -d= -f2 | cut -d, -f1)"
  for _ in $(seq 1 30); do
    code=$(curl -ks --max-time 10 -o /dev/null -w '%{http_code}' -H "Host: $first_host" https://127.0.0.1/login/ || true)
    [ "$code" = 200 ] && break
    sleep 1
  done
  [ "${code:-}" = 200 ] || { echo "health check failed (HTTP ${code:-none}); the previous release was $previous (rollback-release.sh)" >&2; journalctl -u clinic-web -n 30 --no-pager >&2; exit 1; }   # the exit trap disables the socket and stops web
  phase "healthy: GET /login/ -> 200 through nginx"
  # Timers are started here, not at provisioning: a backup or cleanup before the application exists is noise.
  systemctl enable --now clinic-backup.timer clinic-cleanup.timer clinic-health.timer >/dev/null
  phase "posture and grant audit"
  if ! /usr/local/sbin/clinic-audit; then
    systemctl disable --now clinic-web.socket 2>/dev/null || true; systemctl stop clinic-web.service 2>/dev/null || true
    systemctl disable --now clinic-cleanup.timer >/dev/null 2>&1 || true
    record_state audit-failed-not-serving
    echo "clinic-audit FAILED: the release is not left serving (socket disabled, web and the cleanup timer stopped). Fix the cause, or roll back with rollback-release.sh." >&2; exit 1
  fi
  # healthy and audited: record that first (a power loss after the next line must not leave `switching` behind), then the socket
  # comes back at boot, and a failure of the bookkeeping below no longer takes the application down
  record_ok
  rm -f "$DIRTY"
  systemctl enable clinic-web.socket >/dev/null 2>&1
  stopped=0
fi

# ---- 4. record, prune ---------------------------------------------------------------------------------------
if [[ "$flags" == *" --no-start "* ]]; then
  # migrated and checked, never started or audited: not a release that served, so nothing is pruned and the next deploy keeps `previous`
  record_state migrated-not-started
  echo "recorded $sha as migrated-not-started (not pruned)"; exit 0
fi
record_ok
after="$(runuser -u postgres -- psql -d clinic -Atc 'select count(*) from django_migrations' 2>/dev/null || echo n/a)"
printf '%s deploy %s previous=%s migrations_before=%s migrations_after=%s seconds=%s\n' "$(date -u +%FT%TZ)" "$sha" "$(basename "${previous:-none}")" "${before:-n/a}" "$after" "$(( $(date +%s) - t0 ))" >> /var/lib/clinic/releases.log
# Keep the current and the previous release; nothing else.
keep="$(basename "$REL") $(basename "${previous:-none}")"
for d in "$ROOT"/releases/*/; do
  b="$(basename "$d")"; [[ " $keep " == *" $b "* ]] || { rm -rf "$d"; echo "pruned release $b"; }
done
rm -rf "$ROOT/legacy-app" "$ROOT/legacy-venv"
echo "deployed $sha in $(( $(date +%s) - t0 )) s (previous release: $(basename "${previous:-none}"))"
