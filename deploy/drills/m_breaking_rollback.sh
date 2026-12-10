#!/usr/bin/env bash
# Drill (m): a rollback past a migration that is NOT backward compatible is refused (T16 "incompatible migration").
# The S08 merge carries clinic_finance.0022_pay_reduction (RemoveConstraint, AlterField, AddConstraint): the
# classifier calls it breaking. This drill deploys the S05 merge, seeds it, deploys the S08 merge over it and tries
# to roll back: the script must refuse, even with the attestation flag, and change nothing; the way back is then the
# restore boundary (the pre-release set the S08 deploy took), after which the S05 release serves the restored data.
#   deploy/drills/m_breaking_rollback.sh
set -uo pipefail
. "$(dirname "$0")/../lib/common.sh"
RIG="$RIG_DEPLOY/host/rig.sh"; KEY="$RIG_HOME/secrets/recovery.key"
OLD="$(git -C "$RIG_REPO_ROOT" rev-parse 266ab7a^{commit} 2>/dev/null || git -C "$RIG_REPO_ROOT" rev-parse 266ab7a99)"
NEW="$(git -C "$RIG_REPO_ROOT" rev-parse 948735a^{commit} 2>/dev/null || git -C "$RIG_REPO_ROOT" rev-parse 948735abf)"
results_begin m_breaking_rollback "Drill (m): rollback past a breaking migration is refused; restore boundary"
vm_ssh 'sudo clinic-wipe-db --yes-destroy-database-clinic --like-the-role-script; sudo rm -f /var/lib/clinic/rig/logins.json' >/dev/null
vm_ssh 'sudo touch /var/lib/clinic/allow-legacy-release'; trap 'vm_ssh "sudo rm -f /var/lib/clinic/allow-legacy-release" >/dev/null 2>&1' EXIT
bash "$RIG" deploy "$OLD" >"$RIG_HOME/m-1.log" 2>&1 && result_pass "S05 merge ${OLD:0:9} deployed" || { result_fail "deploy of the old commit failed"; results_end "-" "-"; exit 1; }
bash "$RIG" seed identity,catalogue,purchasing,stock,issues,finance small >"$RIG_HOME/m-seed.log" 2>&1 && result_pass "synthetic world seeded on the S05 merge"
bash "$RIG" deploy "$NEW" >"$RIG_HOME/m-2.log" 2>&1 && result_pass "S08 merge ${NEW:0:9} deployed over it (pre-release recovery set taken first)" || result_fail "deploy of the S08 merge failed"
grep -E "pre-release recovery set|migrate as" "$RIG_HOME/m-2.log" | result_block "Release phases that matter:"
cur="$(vm_ssh 'readlink /srv/clinic/app')"
vm_ssh 'sudo /opt/clinic-rig/deploy/vm/rollback-release.sh previous' >"$RIG_HOME/m-rb1.log" 2>&1; rc1=$?
result_block "rollback-release.sh previous (output):" < "$RIG_HOME/m-rb1.log"
[ "$rc1" = 3 ] && grep -q "REFUSED: a migration removes or renames" "$RIG_HOME/m-rb1.log" && result_pass "refused (exit 3, verdict breaking)" || result_fail "expected a refusal for a breaking migration, got exit $rc1"
vm_ssh 'sudo /opt/clinic-rig/deploy/vm/rollback-release.sh previous --read-the-migrations' >"$RIG_HOME/m-rb2.log" 2>&1; rc2=$?
[ "$rc2" = 3 ] && result_pass "still refused with --read-the-migrations: a breaking verdict cannot be attested away (exit 3)" || result_fail "the attestation flag overrode a breaking verdict (exit $rc2)"
[ "$(vm_ssh 'readlink /srv/clinic/app')" = "$cur" ] && result_pass "nothing changed: the S08 release is still current" || result_fail "the symlink moved on a refused rollback"
# restore boundary: the newest set is the pre-release set of the S08 deploy
vm_ssh 'sudo ls -1 /var/backups/clinic/sets | grep "[.]tar[.]age$" | tail -3' | result_block "Sets on the host (the newest is the pre-release set):"
bash "$RIG_DEPLOY/host/offsite-pull.sh" >/dev/null 2>&1
pre="$(ls -1 "$RIG_HOME/offsite" | grep '[.]tar[.]age$' | tail -1)"
vm_ssh 'sudo clinic-wipe-db --yes-destroy-database-clinic --like-the-role-script; sudo rm -f /var/lib/clinic/rig/logins.json' >/dev/null
vm_scp_to "$RIG_HOME/offsite/$pre" /tmp/set.tar.age >/dev/null; vm_scp_to "$RIG_HOME/offsite/$pre.sha256" /tmp/set.tar.age.sha256 >/dev/null
# GS-15: the S08 release is still current and the set is S05-era: the restore must REFUSE and leave the application stopped
vm_ssh 'sudo clinic-restore /tmp/set.tar.age /dev/stdin' < "$KEY" >"$RIG_HOME/m-restore-refused.log" 2>&1; rcr=$?
grep -E "RESTORE NOT ACCEPTED|breaking" "$RIG_HOME/m-restore-refused.log" | head -4 | result_block "Restore of the S05-era set while the S08 release is current:"
code=$(curl -ks --max-time 10 -o /dev/null -w '%{http_code}' "https://$(vm_ip)/login/")
[ "$rcr" != 0 ] && grep -q "RESTORE NOT ACCEPTED" "$RIG_HOME/m-restore-refused.log" && [ "$code" = 502 ] && result_pass "refused (exit $rcr) and not serving (HTTP $code): the S08 code was not put on the S05 schema" || result_fail "the restore started the application on a mismatched release (exit $rcr, HTTP $code)"
# the way the runbook gives: put the matching release in place without migrating, wipe, restore
vm_ssh "sudo bash /opt/clinic-rig/deploy/vm/deploy-release.sh $OLD --no-migrate" >"$RIG_HOME/m-switch.log" 2>&1 && result_pass "S05 release put in place with --no-migrate" || result_fail "switching to the S05 release failed"
vm_ssh 'sudo clinic-wipe-db --yes-destroy-database-clinic --like-the-role-script' >/dev/null
vm_ssh 'sudo clinic-restore /tmp/set.tar.age /dev/stdin' < "$KEY" >"$RIG_HOME/m-restore.log" 2>&1 && result_pass "restored the pre-release set (S05-era schema) from the PC's copy under the matching release" || { result_fail "restore failed"; tail -6 "$RIG_HOME/m-restore.log" | result_block "log:"; }
grep -E "^\[restore" "$RIG_HOME/m-restore.log" | result_block "Restore phases:"
# mirror gap: the previous release is now S08, whose migrations are NOT applied to this database
vm_ssh 'sudo /opt/clinic-rig/deploy/vm/rollback-release.sh previous' >"$RIG_HOME/m-rb3.log" 2>&1; rc3=$?
tail -6 "$RIG_HOME/m-rb3.log" | result_block "rollback-release.sh previous (target S08, database at the S05 schema):"
[ "$rc3" = 3 ] && grep -q "NOT applied" "$RIG_HOME/m-rb3.log" && result_pass "a rollback to a release whose migrations are not applied is refused (exit 3)" || result_fail "the classifier let the S08 release onto the S05 schema (exit $rc3)"
code=$(curl -ks -o /dev/null -w '%{http_code}' "https://$(vm_ip)/login/"); [ "$code" = 200 ] && result_pass "the S05 release serves the restored data (GET /login/ 200)" || result_fail "GET /login/ -> $code"
vm_ssh 'sudo clinic-verify' >/dev/null 2>&1 && result_pass "invariants hold on the restored data under the S05 release" || result_fail "invariants fail"
# leave the rig on the current commit, as the other drills expect
bash "$RIG" deploy "$(git -C "$RIG_REPO_ROOT" rev-parse HEAD)" >"$RIG_HOME/m-final.log" 2>&1 && result_pass "the rig is back on the current commit" || result_fail "redeploying the current commit failed"
results_end "A migration that removes a constraint and alters a column (S08, clinic_finance.0022) is classified breaking; the rollback script refuses to put the S05 release back over it, with or without the attestation flag, and changes nothing; the restore boundary (the pre-release recovery set from the offsite copy) puts the schema back and the S05 release then runs." \
"That the classifier would catch every incompatible migration (it reads operation names, not SQL); loss of data written between the pre-release set and the decision (nothing was written in this drill); rollback under load."
