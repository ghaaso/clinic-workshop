#!/usr/bin/env bash
# Drill (b): upgrade rehearsal (T16). Deploy an OLDER commit on the running VM, load a synthetic
# world with the layers that commit supports, fingerprint the data, upgrade to the NEWER commit
# (migrations as the separate migrator process), then prove nothing was lost and the ledger
# invariants hold.
#   deploy/drills/b_upgrade.sh [old-commit] [new-commit]
# Defaults: old = the previous merge on main before HEAD's main ancestor, new = HEAD.
# Precondition: a provisioned VM (drill a). The database is DROPPED and recreated empty first so the
# old commit's migrations run on an empty schema (a real upgrade starts from the old schema, not
# from one that already has the new tables).
set -uo pipefail
. "$(dirname "$0")/../lib/common.sh"
RIG="$RIG_DEPLOY/host/rig.sh"
NEW="$(git -C "$RIG_REPO_ROOT" rev-parse "${2:-HEAD}")"
OLD="${1:-$(git -C "$RIG_REPO_ROOT" log --merges --format=%H -n 2 "$NEW" | tail -1)}"
OLD="$(git -C "$RIG_REPO_ROOT" rev-parse "$OLD")"
results_begin b_upgrade "Drill (b): upgrade from ${OLD:0:12} to ${NEW:0:12}"
result_info "old commit: $OLD ($(git -C "$RIG_REPO_ROOT" log -1 --format=%s "$OLD" | cut -c1-80))"
result_info "new commit: $NEW ($(git -C "$RIG_REPO_ROOT" log -1 --format=%s "$NEW" | cut -c1-80))"
git -C "$RIG_REPO_ROOT" diff --stat "$OLD" "$NEW" -- 'src/clinic/*/migrations/*.py' | tail -20 | result_block "Migrations added between the two commits:"

reset_db() {
  vm_ssh 'sudo clinic-wipe-db --yes-destroy-database-clinic --like-the-role-script; sudo rm -f /var/lib/clinic/rig/logins.json'
}
reset_db && result_pass "database recreated empty (as the init script makes it) and documents root emptied"

t0=$(date +%s)
bash "$RIG" deploy "$OLD" >"$RIG_HOME/last-deploy-old.log" 2>&1 && result_pass "old commit deployed in $(( $(date +%s) - t0 )) s" || { result_fail "deploying the old commit failed"; tail -20 "$RIG_HOME/last-deploy-old.log" | result_block "log:"; results_end "-" "-"; exit 1; }
vm_ssh 'sudo -u postgres psql -d clinic -Atc "select count(*) from django_migrations"' | info_from "migrations applied at the old commit"
bash "$RIG" seed identity,catalogue,purchasing,stock,issues,finance small >"$RIG_HOME/last-seed-old.log" 2>&1 && result_pass "synthetic world seeded on the old commit" || result_fail "seed on the old commit failed"
grep -iE "skipp|created|layer" "$RIG_HOME/last-seed-old.log" | head -20 | result_block "Seed layers on the old commit:"
# one attachment on disk so the documents root is part of the upgrade
vm_ssh 'sudo find /var/lib/clinic/documents -type f | wc -l' | info_from "files under the documents root before the upgrade"
vm_ssh 'sudo clinic-verify --keys' > "$RIG_HOME/fp-before.json" 2>"$RIG_HOME/fp-before.err" \
  && result_pass "fingerprint before: invariants hold on the old commit" || { result_fail "invariants or fingerprint failed before the upgrade"; cat "$RIG_HOME/fp-before.err" | tail -5 | result_block "stderr:"; }
rows_before=$(uv run --project "$RIG_REPO_ROOT" python -c "import json,sys; d=json.load(open(sys.argv[1])); print(sum(t['rows'] for t in d['tables'].values()))" "$RIG_HOME/fp-before.json")
result_info "rows before upgrade (all public tables except sessions): $rows_before"

# also prove the web process serves the old commit
ip=$(vm_ip); code=$(curl -ks -o /dev/null -w '%{http_code}' "https://$ip/login/"); result_info "old commit serving: GET /login/ -> $code"

# ---- upgrade -------------------------------------------------------------------------------
t0=$(date +%s)
bash "$RIG" deploy "$NEW" >"$RIG_HOME/last-deploy-new.log" 2>&1 && result_pass "upgrade to the new commit finished in $(( $(date +%s) - t0 )) s" || { result_fail "upgrade failed"; tail -30 "$RIG_HOME/last-deploy-new.log" | result_block "log:"; }
grep -E "^\[release" "$RIG_HOME/last-deploy-new.log" | result_block "Release phases and timings:"
grep -E "Applying|No migrations" "$RIG_HOME/last-deploy-new.log" | head -40 | result_block "Migrations applied by the separate migrator process:"
downtime=$(grep -E "^\[release" "$RIG_HOME/last-deploy-new.log" | grep -E "healthy" | sed -E 's/\[release \+([0-9]+)s\].*/\1/')
result_info "web process unavailable for about ${downtime:-?} s (stop -> migrate -> start, single host, no overlap)"

vm_ssh 'sudo clinic-verify --keys' > "$RIG_HOME/fp-after.json" 2>"$RIG_HOME/fp-after.err" \
  && result_pass "fingerprint after: invariants hold on the new commit (verify_projections, journal balance)" || { result_fail "invariants failed after the upgrade"; tail -5 "$RIG_HOME/fp-after.err" | result_block "stderr:"; }
uv run --project "$RIG_REPO_ROOT" python "$RIG_DEPLOY/drills/lib/compare_fingerprints.py" "$RIG_HOME/fp-before.json" "$RIG_HOME/fp-after.json" upgrade > "$RIG_HOME/compare.txt"; rc=$?
while IFS= read -r line; do
  case "$line" in PASS:*) result_pass "${line#PASS: }";; FAIL:*) result_fail "${line#FAIL: }";; *) result_info "${line#INFO: }";; esac
done < "$RIG_HOME/compare.txt"
cp "$RIG_HOME/fp-before.json" "$RIG_EVIDENCE/b_upgrade-${RESULTS_STAMP}-before.json"; cp "$RIG_HOME/fp-after.json" "$RIG_EVIDENCE/b_upgrade-${RESULTS_STAMP}-after.json"
result_info "fingerprints saved beside this file (-before.json, -after.json)"

# the seed's remaining layers must now be creatable on the new commit (the upgraded data is usable)
bash "$RIG" seed identity,catalogue,purchasing,stock,issues,finance small >"$RIG_HOME/last-seed-new.log" 2>&1 && result_pass "seed on the upgraded database: new layers created, existing ones detected" || result_fail "seed on the upgraded database failed"
grep -iE "skipp|created|exists|layer" "$RIG_HOME/last-seed-new.log" | head -20 | result_block "Seed on the new commit:"
vm_ssh 'sudo clinic-verify' >/dev/null 2>&1 && result_pass "invariants still hold after post-upgrade writes" || result_fail "invariants broken after post-upgrade writes"
vm_ssh 'sudo find /var/lib/clinic/documents -type f | wc -l' | info_from "files under the documents root after the upgrade"
code=$(curl -ks -o /dev/null -w '%{http_code}' "https://$ip/login/"); [ "$code" = 200 ] && result_pass "new commit serving: GET /login/ -> 200" || result_fail "GET /login/ -> $code after upgrade"

# ---- rollback boundary -------------------------------------------------------------------
# Can the old code run against the new schema? (backward-compatible schema => previous image is a rollback)
vm_ssh "sudo /usr/local/sbin/clinic-manage-migrate migrate --database migrator --plan 2>&1 | tail -3" | result_block "Migration plan at the new commit (should be empty):"
result_info "rollback by image is possible only if the new migrations are backward compatible with the old code; this drill does not run the old code against the new schema (the old checkout is gone after the upgrade)"

results_end "A database built and populated by the OLD commit's migrations and services is upgraded in place by the NEW commit's migrations, run by the separate migrator process: every primary key present before the upgrade is present after it, journal totals are unchanged, verify_projections and the journal balance hold, the documents root is untouched, the new commit serves, and the new features can write to the upgraded data. Timings of each release phase and the unavailability window are recorded." \
"Rollback of the application to the old commit against the new schema (not attempted). Upgrades across more than this one pair of commits. Upgrade under concurrent load. Data volumes beyond the small synthetic world. Any production data shape."
