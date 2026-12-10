#!/usr/bin/env bash
# Drill (h): versioned release, chained upgrade across every slice merge (the S01 to S10 migrations, T16),
# rollback of the code, a refused rollback, and the restore boundary.
#   deploy/drills/h_release_rollback.sh
# Environment: H_HOPS="<sha> <sha> ..." overrides the default chain (the slice merge commits on main, oldest
# first, then HEAD).
# What it does, in order:
#   1. wipes the database, deploys the first commit with deploy-release.sh, seeds the synthetic world with the
#      layers that commit supports, then BACKS UP the populated database, pulls the set to the PC (the
#      rehearsal offsite), wipes the database again and RESTORES it from that set only: the representative
#      restored copy that every later upgrade runs against;
#   2. for each next commit: fingerprint, deploy (pre-release recovery set, stop, switch, migrate as the
#      migrator, collectstatic, check, start, health, audit), fingerprint again and compare (every earlier
#      primary key still present, invariants hold, journal totals unchanged), classify the migrations the
#      previous release lacks, seed again (the new layers write to the upgraded data);
#   3. rolls the code back one release (refused or accepted by the classification), proves the old code
#      serves and the invariants hold, and rolls forward again;
#   4. checks the classifier on one operation of each kind;
#   5. exercises the restore boundary: takes a set, makes one write after it, wipes, restores that set from the
#      PC's copy alone and shows exactly what was lost.
set -uo pipefail
. "$(dirname "$0")/../lib/common.sh"
RIG="$RIG_DEPLOY/host/rig.sh"
KEY="$RIG_HOME/secrets/recovery.key"
DEFAULT_HOPS="53aca6d 842b456 37c172d 864ab5e 62e10e3 a587f9f 266ab7a 948735a ede500f b573e73 HEAD"
HOPS="${H_HOPS:-$DEFAULT_HOPS}"
results_begin h_release_rollback "Drill (h): chained release upgrades S01 to S10 to HEAD, rollback and restore boundary"
read -r -a HOP_ARRAY <<<"$HOPS"
full() { git -C "$RIG_REPO_ROOT" rev-parse "$1^{commit}"; }
subject() { git -C "$RIG_REPO_ROOT" log -1 --format=%s "$1" | cut -c1-70; }
sum_rows() { uv run --project "$RIG_REPO_ROOT" python -c "import json,sys; d=json.load(open(sys.argv[1])); print(sum(t['rows'] for t in d['tables'].values()))" "$1"; }

wipe_db() {
  vm_ssh 'sudo clinic-wipe-db --yes-destroy-database-clinic --like-the-role-script; sudo rm -f /var/lib/clinic/rig/logins.json' >/dev/null
}
newest_set() { ls -1 "$RIG_HOME/offsite" | grep '[.]tar[.]age$' | tail -1; }
restore_set() { # <set file name in the PC's offsite folder>
  local set="$RIG_HOME/offsite/$1"
  vm_scp_to "$set" /tmp/set.tar.age >/dev/null; vm_scp_to "$set.sha256" /tmp/set.tar.age.sha256 >/dev/null
  vm_ssh 'sudo clinic-restore /tmp/set.tar.age /dev/stdin' < "$KEY"
}

# ---- 1. first commit, populated, backed up, restored ---------------------------------------------
first="$(full "${HOP_ARRAY[0]}")"
result_info "chain: $(for h in "${HOP_ARRAY[@]}"; do printf '%s ' "$(full "$h" | cut -c1-9)"; done)"
vm_ssh 'sudo touch /var/lib/clinic/allow-legacy-release'; trap 'vm_ssh "sudo rm -f /var/lib/clinic/allow-legacy-release" >/dev/null 2>&1' EXIT
wipe_db && result_pass "database wiped (as the init script makes it) and documents root emptied"
t0=$(date +%s)
bash "$RIG" deploy "$first" >"$RIG_HOME/h-deploy-0.log" 2>&1 && result_pass "first release ${first:0:9} ($(subject "$first")) deployed in $(( $(date +%s) - t0 )) s" || { result_fail "first deploy failed"; tail -20 "$RIG_HOME/h-deploy-0.log" | result_block "log:"; results_end "-" "-"; exit 1; }
bash "$RIG" seed identity,catalogue,purchasing,stock,issues,finance small >"$RIG_HOME/h-seed-0.log" 2>&1 && result_pass "synthetic world seeded on ${first:0:9}" || result_fail "seed on the first commit failed"
grep -E "^layer" "$RIG_HOME/h-seed-0.log" | result_block "Seed layers on ${first:0:9}:"
vm_ssh 'sudo clinic-backup' >/dev/null 2>&1 && bash "$RIG_DEPLOY/host/offsite-pull.sh" >/dev/null 2>&1 && result_pass "populated database backed up and pulled to the PC (rehearsal offsite)" || result_fail "backup or pull failed"
set_name="$(newest_set)"
vm_ssh 'sudo clinic-verify --keys' > "$RIG_HOME/h-fp-source.json" 2>/dev/null
wipe_db
t_r=$(date +%s)
restore_set "$set_name" >"$RIG_HOME/h-restore-0.log" 2>&1 && result_pass "restored from the offsite set only in $(( $(date +%s) - t_r )) s (the representative restored copy for the upgrades)" || { result_fail "restore of the first-commit set failed"; tail -10 "$RIG_HOME/h-restore-0.log" | result_block "log:"; }
grep -E "^\[restore|WARNING|RESTORE" "$RIG_HOME/h-restore-0.log" | result_block "Restore phases (first commit's era; verify_grants does not exist yet there):"
vm_ssh 'sudo systemctl start clinic-web.service' 2>/dev/null
vm_ssh 'sudo clinic-verify --keys' > "$RIG_HOME/h-fp-0.json" 2>/dev/null && result_pass "restored copy: invariants hold" || result_fail "restored copy: invariants fail"
uv run --project "$RIG_REPO_ROOT" python "$RIG_DEPLOY/drills/lib/compare_fingerprints.py" "$RIG_HOME/h-fp-source.json" "$RIG_HOME/h-fp-0.json" upgrade >"$RIG_HOME/h-cmp-0.txt"
grep '^FAIL' "$RIG_HOME/h-cmp-0.txt" | while read -r l; do result_fail "restored copy vs source: ${l#FAIL: }"; done
grep -q '^FAIL' "$RIG_HOME/h-cmp-0.txt" || result_pass "restored copy: every primary key of the source is present; journal totals equal"
result_info "rows in the restored copy: $(sum_rows "$RIG_HOME/h-fp-0.json"); migrations applied: $(vm_ssh 'sudo -u postgres psql -d clinic -Atc "select count(*) from django_migrations"')"
prev_fp="$RIG_HOME/h-fp-0.json"

# ---- 2. the chain -------------------------------------------------------------------------------
printf '| Hop | From | To | Release s | Web down s | Migrations before | after | Rows before | after | Migrations the previous release lacks, classified |\n| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |\n' > "$RIG_HOME/h-table.md"
hop=0; prev_sha="$first"
for target in "${HOP_ARRAY[@]:1}"; do
  hop=$((hop + 1)); sha="$(full "$target")"
  t0=$(date +%s)
  bash "$RIG" deploy "$sha" >"$RIG_HOME/h-deploy-$hop.log" 2>&1; rc=$?
  secs=$(( $(date +%s) - t0 ))
  if [ "$rc" != 0 ]; then result_fail "hop $hop to ${sha:0:9} ($(subject "$sha")) FAILED after $secs s"; tail -15 "$RIG_HOME/h-deploy-$hop.log" | result_block "log:"; break; fi
  down=$(grep -E "^\[release" "$RIG_HOME/h-deploy-$hop.log" | grep -E "stop socket" | sed -E 's/\[release \+([0-9]+)s\].*/\1/' | head -1)
  up=$(grep -E "^\[release" "$RIG_HOME/h-deploy-$hop.log" | grep -E "healthy" | sed -E 's/\[release \+([0-9]+)s\].*/\1/' | head -1)
  mig="$(vm_ssh 'sudo tail -1 /var/lib/clinic/releases.log' | sed -E 's/.*migrations_before=([0-9a-z\/]+) migrations_after=([0-9]+).*/\1 \2/')"
  vm_ssh 'sudo clinic-verify --keys' > "$RIG_HOME/h-fp-$hop.json" 2>"$RIG_HOME/h-fp-$hop.err" && result_pass "hop $hop ${prev_sha:0:9} -> ${sha:0:9} ($(subject "$sha")): deployed in $secs s, invariants hold" || result_fail "hop $hop: invariants fail after the upgrade"
  uv run --project "$RIG_REPO_ROOT" python "$RIG_DEPLOY/drills/lib/compare_fingerprints.py" "$prev_fp" "$RIG_HOME/h-fp-$hop.json" upgrade >"$RIG_HOME/h-cmp-$hop.txt"
  grep '^FAIL' "$RIG_HOME/h-cmp-$hop.txt" | while read -r l; do result_fail "hop $hop: ${l#FAIL: }"; done
  grep -q '^FAIL' "$RIG_HOME/h-cmp-$hop.txt" || result_pass "hop $hop: every primary key present before is present after; journal totals unchanged"
  klass="$(vm_ssh "sudo bash -c 'applied=\$(mktemp); runuser -u postgres -- psql -d clinic -Atc \"select app||chr(32)||name from django_migrations\" > \$applied; python3 /opt/clinic-rig/deploy/vm/files/release_compat.py --target /srv/clinic/releases/${prev_sha:0:12} --current /srv/clinic/app --applied \$applied; rm -f \$applied' 2>&1" | tr '\n' ';' | cut -c1-700)"
  rows_b=$(sum_rows "$prev_fp"); rows_a=$(sum_rows "$RIG_HOME/h-fp-$hop.json")
  printf '| %s | %s | %s | %s | %s | %s | %s | %s | %s | %s |\n' "$hop" "${prev_sha:0:9}" "${sha:0:9}" "$secs" "$(( ${up:-0} - ${down:-0} ))" "$(echo "$mig" | cut -d' ' -f1)" "$(echo "$mig" | cut -d' ' -f2)" "$rows_b" "$rows_a" "${klass}" >> "$RIG_HOME/h-table.md"
  bash "$RIG" seed identity,catalogue,purchasing,stock,issues,finance small >"$RIG_HOME/h-seed-$hop.log" 2>&1 && result_pass "hop $hop: the seed runs on the upgraded database (layers the new commit supports are created)" || result_fail "hop $hop: seed on the upgraded database failed"
  vm_ssh 'sudo clinic-verify --keys' > "$RIG_HOME/h-fp-$hop.json" 2>/dev/null
  prev_fp="$RIG_HOME/h-fp-$hop.json"; prev_sha="$sha"
done
cat "$RIG_HOME/h-table.md" >> "$RESULTS_FILE"; printf '\n' >> "$RESULTS_FILE"
# (the rollback below goes back to the S10 release, which has no verify_grants: the legacy allowance stays until the roll-forward)
vm_ssh 'sudo cat /var/lib/clinic/releases.log' | result_block "Release log on the host:"

# ---- 3. rollback of the code --------------------------------------------------------------------
vm_ssh 'sudo ls /srv/clinic/releases; readlink /srv/clinic/app' | result_block "Releases on the host after the chain (current and previous only):"
cur_before="$(vm_ssh 'readlink /srv/clinic/app')"
vm_ssh 'sudo /opt/clinic-rig/deploy/vm/rollback-release.sh previous' >"$RIG_HOME/h-rollback-1.log" 2>&1; rc1=$?
result_info "rollback of the code to the previous release: exit $rc1"
tail -25 "$RIG_HOME/h-rollback-1.log" | result_block "rollback-release.sh previous (output):"
if [ "$rc1" = 3 ]; then
  [ "$(vm_ssh 'readlink /srv/clinic/app')" = "$cur_before" ] && result_pass "the refused rollback changed nothing (the current release is still $(basename "$cur_before"))" || result_fail "a refused rollback moved the symlink"
  vm_ssh 'sudo /opt/clinic-rig/deploy/vm/rollback-release.sh previous --read-the-migrations' >"$RIG_HOME/h-rollback-2.log" 2>&1; rc2=$?
  tail -12 "$RIG_HOME/h-rollback-2.log" | result_block "rollback-release.sh previous --read-the-migrations (output; the attestation is this drill's reading of the migration list above):"
  [ "$rc2" = 0 ] && result_pass "with the attestation the code rollback completed" || result_fail "the attested rollback failed (exit $rc2)"
elif [ "$rc1" = 0 ]; then
  result_pass "code rollback accepted without a person: the classification was none or additive"
else
  result_fail "rollback exited $rc1"
fi
code=$(curl -ks -o /dev/null -w '%{http_code}' "https://$(vm_ip)/login/"); [ "$code" = 200 ] && result_pass "the previous release serves against the migrated database: GET /login/ -> 200" || result_fail "GET /login/ -> $code after rollback"
vm_ssh 'sudo clinic-verify' >/dev/null 2>&1 && result_pass "ledger and journal invariants hold with the previous release running" || result_fail "invariants fail after the rollback"
bash "$RIG" seed identity,catalogue,purchasing,stock,issues,finance small >"$RIG_HOME/h-seed-rb.log" 2>&1 && result_pass "the previous release can still run its idempotent postings against the migrated database" || result_info "the previous release's seed against the migrated database exited non-zero (see the block): a write the old code could not make"
tail -4 "$RIG_HOME/h-seed-rb.log" | result_block "Seed by the previous release against the migrated database:"
vm_ssh 'sudo tail -2 /var/lib/clinic/releases.log' | result_block "Release log after the rollback:"
bash "$RIG" deploy "$(full HEAD)" >"$RIG_HOME/h-forward.log" 2>&1 && result_pass "rolled forward again with deploy-release.sh (the newer release was kept on disk and reused)" || result_fail "roll forward failed"
grep -E "already built|reusing" "$RIG_HOME/h-forward.log" | result_block "Roll forward reused the kept release:"
# from here the audit and the restore run at the current release, which has verify_grants: no legacy allowance
vm_ssh 'sudo rm -f /var/lib/clinic/allow-legacy-release'

# ---- 4. classification check on the host ---------------------------------------------------------
vm_ssh 'sudo clinic-python /opt/clinic-rig/deploy/vm/files/check_release_compat.py' >"$RIG_HOME/h-classify.txt" 2>&1 && result_pass "classify() gives the verdict the rollback script relies on for one operation of each kind" || result_fail "classify() differs from the expected verdicts"
result_block "classify() on Django's own migration operation classes:" < "$RIG_HOME/h-classify.txt"
vm_ssh 'sudo clinic-audit' | tail -30 | result_block "clinic-audit after the chain:"

# ---- 5. restore boundary ------------------------------------------------------------------------
# A release that cannot be undone in place takes a pre-release recovery set first. The boundary: stop, wipe,
# restore THAT set from the PC's offsite copy alone, start the previous release, and accept that anything
# written after the set is gone. A write after the set is made on purpose (a wrong sign-in writes an audit
# event) so the loss is visible and measured.
vm_ssh 'sudo clinic-backup' >/dev/null 2>&1; bash "$RIG_DEPLOY/host/offsite-pull.sh" >/dev/null 2>&1
pre_set="$(newest_set)"
vm_ssh 'sudo clinic-verify --keys' > "$RIG_HOME/h-fp-at-set.json" 2>/dev/null
ip="$(vm_ip)"; jar=$(mktemp); tok=$(curl -ks -c "$jar" "https://$ip/login/" | grep -o 'name="csrfmiddlewaretoken" value="[^"]*"' | head -1 | cut -d'"' -f4)
curl -ks -b "$jar" -c "$jar" -o /dev/null -e "https://$ip/login/" -d "csrfmiddlewaretoken=$tok&username=syn-reader&password=wrong-on-purpose-1" "https://$ip/login/"; rm -f "$jar"
vm_ssh 'sudo clinic-verify --keys' > "$RIG_HOME/h-fp-after-write.json" 2>/dev/null
rows_set=$(sum_rows "$RIG_HOME/h-fp-at-set.json"); rows_live=$(sum_rows "$RIG_HOME/h-fp-after-write.json")
result_info "restore boundary: set $pre_set holds $rows_set rows; one write after it brought the live database to $rows_live rows"
wipe_db
t_b=$(date +%s)
restore_set "$pre_set" >"$RIG_HOME/h-restore-boundary.log" 2>&1 && result_pass "restore-boundary restore finished in $(( $(date +%s) - t_b )) s from the offsite copy alone" || { result_fail "restore-boundary restore failed"; tail -12 "$RIG_HOME/h-restore-boundary.log" | result_block "log:"; }
grep -E "^\[restore|RESTORE" "$RIG_HOME/h-restore-boundary.log" | result_block "Restore phases:"
vm_ssh 'sudo clinic-verify --keys' > "$RIG_HOME/h-fp-restored.json" 2>/dev/null && result_pass "invariants hold after the boundary restore" || result_fail "invariants fail after the boundary restore"
rows_restored=$(sum_rows "$RIG_HOME/h-fp-restored.json")
[ "$rows_restored" = "$rows_set" ] && result_pass "the restored database has exactly the set's $rows_set rows; the $((rows_live - rows_set)) row(s) written after the set are the accepted loss" || result_fail "restored rows $rows_restored differ from the set's $rows_set"
vm_ssh 'sudo clinic-audit' | tail -14 | result_block "clinic-audit after the boundary restore (verify_grants included):"
code=$(curl -ks -o /dev/null -w '%{http_code}' "https://$ip/login/"); [ "$code" = 200 ] && result_pass "the application serves the restored database: GET /login/ -> 200" || result_fail "GET /login/ -> $code after the boundary restore"

results_end "A representative synthetic database built by the first slice merge's code and services was backed up, pulled to the PC, restored from that set alone and then upgraded in place through every later slice merge up to this commit by deploy-release.sh: at each hop every earlier primary key was still present, the ledger and journal invariants held, journal totals were unchanged and the new commit's seed wrote to the upgraded data. The migrations each hop added were classified. The code was rolled back one release (accepted, or refused and then accepted after the migrations were read, per the output) with the previous release serving the migrated database, rolled forward again, and the restore boundary (recovery set, one later write, wipe, restore from the PC's copy) was exercised and its loss measured." \
"Data loss by a migration that rewrites populated rows is shown only where the chain's migrations do so (most create tables; see the classification column). The rehearsal database is small (hundreds of rows per hop, not the plan's volumes). The classification reads operation names and cannot see what a RunSQL does; an 'additive' verdict is not a proof that the old code is happy. No rollback was tried under load. A restore boundary always loses what was written after the set; this drill measures that loss, it does not avoid it."
