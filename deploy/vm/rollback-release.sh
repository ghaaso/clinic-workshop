#!/usr/bin/env bash
# Roll the application CODE back to the previous release. Run as root ON THE VM.
#   rollback-release.sh [<release>|previous] [--read-the-migrations]
# A code rollback never touches the database. It is safe only when the target release can run against the schema
# the database has now, so the script classifies, from the django_migrations rows and the two releases' migration
# FILES (release_compat.py, standard library only: it works even when the newer release cannot start Django):
#   none      the schemas match: the rollback is a code switch (safe)
#   additive  only new tables, indexes and nullable or database-default columns: the old code ignores them
#   review    a migration that runs SQL or Python, adds a constraint, alters a column, adds a foreign key or a
#             Python-only default: refused unless --read-the-migrations after a person read the list printed here
#   breaking  removes or renames something the old code needs, OR the target release carries migrations that are not
#             applied to this database: ALWAYS refused. The way back is the restore boundary (operations-runbook.md,
#             "Roll back past a migration").
# Manual switch when even this script cannot run (verdict `none` only): see the runbook, "Manual switch".
# Order: record, stop timers, stop socket and web, switch, start, health check, audit. If the audit fails the
# release is NOT left serving: the socket and web are stopped and the script exits 1 (D11-09).
set -euo pipefail
ROOT=/srv/clinic
# release.txt (one atomic writer), the migration marker and the failure-state list live in one shared file (GV-04)
# shellcheck source=files/release_state.sh
. "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/files/release_state.sh"
want="${1:-previous}"; shift || true
flags=" $* "
current="$(readlink -f "$ROOT/app")"
if [ "$want" = previous ]; then want="$(rel_field previous)"; fi
[ -n "$want" ] && [ "$want" != none ] || { echo "no previous release is recorded" >&2; exit 2; }
target="$ROOT/releases/${want:0:12}"
[ -f "$target/RELEASE" ] || { echo "release $want is not on this host (kept: $(ls "$ROOT/releases" | paste -sd' '))" >&2; exit 2; }
[ "$(readlink -f "$target")" != "$current" ] || { echo "$want is already the current release. If the last rollback failed (state=$(rel_field state)), the way forward is deploy-release.sh with the full commit of that release: it reuses the release on disk, starts it, health-checks, audits and records. To go to another release, name it." >&2; exit 2; }

applied="$(mktemp)"
stopped=0
# GT-03/GT-11: once stopped, any failure leaves the socket DISABLED and web stopped (a reboot must not serve a release that did not
# pass its health check or audit) and starts the backup timer again so that backups do not silently stop.
fail_closed() {
  local rc=$?
  rm -f "$applied"
  if [ "$rc" != 0 ] && [ "$stopped" = 1 ]; then
    systemctl disable --now clinic-web.socket >/dev/null 2>&1 || true
    systemctl stop clinic-web.service >/dev/null 2>&1 || true
    systemctl enable --now clinic-backup.timer >/dev/null 2>&1 || true
    set_state rolling-back rollback-failed-not-serving || true
    # the record is written before the marker is removed and the socket enabled: a failure of those would leave a success-looking record
    case "$(rel_field state)" in rolled-back-from-*) sed 's/^state=rolled-back-from-.*/state=rollback-failed-not-serving/' "$RELEASE_TXT" | write_release_txt || true ;; esac
    echo "ROLLBACK FAILED: the web socket is DISABLED and web is stopped (a reboot will not serve it); the backup timer was started again, the cleanup timer stays stopped and disabled. See the output above; roll forward with deploy-release.sh or fix the cause." >&2
  fi
}
trap fail_closed EXIT
runuser -u postgres -- psql -d clinic -Atc "select app||' '||name from django_migrations" > "$applied"
verdict_json="$(python3 /opt/clinic-rig/deploy/vm/files/release_compat.py --target "$target" --current "$current" --applied "$applied" 2>&1 || true)"
echo "$verdict_json"
verdict="$(printf '%s' "$verdict_json" | sed -n 's/.*"verdict": "\([a-z]*\)".*/\1/p' | tail -1)"
case "$verdict" in
  none|additive) echo "rollback to ${want:0:12}: $verdict schema difference; proceeding" ;;
  review)
    [[ "$flags" == *" --read-the-migrations "* ]] || { echo "REFUSED: the newer release's migrations need a person to read them (listed above). Re-run with --read-the-migrations after reading, or use the restore boundary." >&2; exit 3; }
    echo "rollback to ${want:0:12}: operator attests the review migrations are safe for the old code" ;;
  breaking)
    echo "REFUSED: a migration removes or renames what the target uses, or the target needs migrations this database lacks. Use the restore boundary instead (operations-runbook.md). Nothing was changed." >&2; exit 3 ;;
  *) echo "REFUSED: the compatibility check did not give a verdict (see output above). Nothing was changed." >&2; exit 3 ;;
esac

start=$(date +%s)
stopped=1
systemctl disable --now clinic-backup.timer clinic-cleanup.timer >/dev/null 2>&1 || true
systemctl disable --now clinic-web.socket >/dev/null 2>&1 || true
systemctl stop clinic-web.service 2>/dev/null || true
flock -w 600 /run/lock/clinic-backup.lock true || echo "WARNING: a backup was still running after ten minutes" >&2   # see deploy-release.sh
# The release that served before this rollback: normally the current one, but when the current one is the product of a failed attempt
# (it never served), the recorded previous is the last good release, and a later retry must keep that one (GU-01 review).
if is_failure_state "$(rel_field state)"; then served_prev="$(rel_field previous)"; else served_prev="$(basename "$current")"; fi
[ -n "$served_prev" ] || served_prev="$(basename "$current")"
# record before switching: a failed rollback must leave `previous` pointing at the release that was serving
printf 'commit=%s\ndeployed_at=%s\nstate=rolling-back\nprevious=%s\n' "$(cat "$target/RELEASE")" "$(date -u +%FT%TZ)" "$served_prev" | write_release_txt
ln -sfn "$target" "$ROOT/app.new" && mv -T "$ROOT/app.new" "$ROOT/app"
ln -sfn "$target/.venv" "$ROOT/venv.new" && mv -T "$ROOT/venv.new" "$ROOT/venv"
systemctl restart clinic-web.socket
systemctl restart clinic-web.service
first_host="$(grep '^DJANGO_ALLOWED_HOSTS=' /etc/clinic/web.env | cut -d= -f2 | cut -d, -f1)"
for _ in $(seq 1 30); do
  code=$(curl -ks --max-time 10 -o /dev/null -w '%{http_code}' -H "Host: $first_host" https://127.0.0.1/login/ || true)
  [ "$code" = 200 ] && break
  sleep 1
done
if [ "${code:-}" != 200 ]; then
  systemctl disable --now clinic-web.socket 2>/dev/null || true; systemctl stop clinic-web.service 2>/dev/null || true
  echo "health check failed after the rollback (HTTP ${code:-none}); stopped. The newer release is $(basename "$current")" >&2
  journalctl -u clinic-web -n 30 --no-pager >&2; exit 1
fi
systemctl enable --now clinic-backup.timer clinic-cleanup.timer >/dev/null   # the audit requires them enabled and active
if ! /usr/local/sbin/clinic-audit; then
  systemctl disable --now clinic-web.socket 2>/dev/null || true; systemctl stop clinic-web.service 2>/dev/null || true
  systemctl disable --now clinic-cleanup.timer >/dev/null 2>&1 || true
  echo "clinic-audit FAILED after the rollback: the release is not left serving (socket disabled, web and the cleanup timer stopped)." >&2; exit 1
fi
# Health check and audit have passed. Order (GV-01, GV-03): the record first, then the migration marker is removed, then the socket is
# enabled. The release that now serves runs on the database as it is and will take writes, so the marker ("the database may differ from
# the protected recovery set") no longer applies: the next deploy takes a new set of THIS database. A crash between the record and the
# removal leaves a marker after a state that is not a failure, which the next deploy ignores and removes.
printf 'commit=%s\ndeployed_at=%s\nstate=rolled-back-from-%s\nprevious=%s\n' "$(cat "$target/RELEASE")" "$(date -u +%FT%TZ)" "$(basename "$current")" "$(basename "$current")" | write_release_txt
rm -f "$DIRTY"
systemctl enable clinic-web.socket >/dev/null 2>&1
stopped=0
printf '%s rollback %s from=%s schema_difference=%s seconds=%s\n' "$(date -u +%FT%TZ)" "$(cat "$target/RELEASE")" "$(basename "$current")" "$verdict" "$(( $(date +%s) - start ))" >> /var/lib/clinic/releases.log
echo "rolled back to $(basename "$target") in $(( $(date +%s) - start )) s; schema difference: $verdict"
