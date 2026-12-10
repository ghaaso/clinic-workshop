#!/usr/bin/env bash
# Drill (o): a release or restore that fails part-way leaves the application NOT serving, also after the VM reboots (GT-03),
# a mistaken restore on a live host changes nothing (GT-04), and the documents lock works after a reboot whichever job runs
# first (GT-05).
#   1. a deploy whose migration fails (the migrator's password is made wrong for the run): exit non-zero, the web socket is
#      disabled and inactive, the backup timer runs, the cleanup timer is stopped; the VM is rebooted and still does not serve;
#      after the reboot the cleanup (as clinic) runs first and then a backup (as root): both succeed (GT-05);
#   2. the migrator's password is put back and the same release is deployed again: it serves (socket enabled);
#   3. clinic-restore pointed at the live database refuses before touching anything: the socket stays enabled and active and
#      the timers keep running (GT-04);
#   4. a restore that fails AFTER the load (clinic-verify made unusable for the run): non-zero exit, socket disabled, VM rebooted,
#      still not serving; then the host is wiped and restored properly and serves again.
#   deploy/drills/o_fail_closed_reboot.sh
#   6. (GV-01) a failed deploy, a SUCCESSFUL rollback, then a deploy: the rollback removes the migration marker, and a marker put back by
#      hand (a crash in that window) is ignored; the deploy takes a NEW pre-release set and protects it.
#   7. (GV-02) deploy --no-start prints no bare start; the same commit deployed again starts it, keeps the recorded previous, takes
#      no new set and clears the marker.
#   8. a failed deploy, the --no-migrate checkout of the restore path (state checked-out-not-migrated), then a fix-forward deploy:
#      the marker survives the checkout and the protected set is not replaced.
#   5. (GU-01) after a failed deploy of commit B, a second attempt of B and then a fixed new commit C keep the release that served
#      before (A) as `previous` and keep the recovery set taken before the first attempt as the protected restore boundary: no new set
#      of the possibly half-migrated database replaces it, and nine later backups do not delete it. B and C have A's tree.
# Precondition: provisioned, seeded VM serving the current commit; the recovery key in the rig's secrets; `rig.sh offsite` works.
set -uo pipefail
. "$(dirname "$0")/../lib/common.sh"
RIG="$RIG_DEPLOY/host/rig.sh"; KEY="$RIG_HOME/secrets/recovery.key"
results_begin o_fail_closed_reboot "Drill (o): failed release and failed restore leave the host not serving across a reboot"
ip="$(vm_ip)"
# By host name: the Hyper-V Default Switch may hand the VM another address when it boots again (it did on the rig), and the
# application only answers to the names and the address it was provisioned with.
code() { curl -ks --max-time 10 -o /dev/null -w '%{http_code}' "https://$RIG_VM_NAME.mshome.net/login/" 2>/dev/null || true; }
state() { vm_ssh 'printf "socket-enabled=%s socket-active=%s web-active=%s backup-timer=%s cleanup-timer=%s\n" "$(systemctl is-enabled clinic-web.socket 2>&1)" "$(systemctl is-active clinic-web.socket 2>&1)" "$(systemctl is-active clinic-web.service 2>&1)" "$(systemctl is-active clinic-backup.timer 2>&1)" "$(systemctl is-active clinic-cleanup.timer 2>&1)"'; }
refresh_ip() { # the VM's address after a reboot, from the Default Switch's DNS name; saved where the other scripts read it
  local new; new="$(ping -n 1 -w 2000 "$RIG_VM_NAME.mshome.net" 2>/dev/null | grep -o '\[[0-9.]*\]' | head -1 | tr -d '[]')"
  if [ -n "$new" ] && [ "$new" != "$(cat "$RIG_HOME/vms/$RIG_VM_NAME.ip")" ]; then echo "$new" > "$RIG_HOME/vms/$RIG_VM_NAME.ip"; result_info "the VM has another address after the reboot: $new (saved)"; fi
}
wait_up() { # after a reboot: ssh answers again
  local i; sleep 5
  for i in $(seq 1 60); do refresh_ip; vm_ssh true >/dev/null 2>&1 && return 0; sleep 3; done
  return 1
}
reboot_vm() {
  vm_ssh 'sudo systemctl reboot' >/dev/null 2>&1 || true
  sleep 15
  wait_up && sleep 10
}
sha="$(vm_ssh 'cat /srv/clinic/app/RELEASE')"
[ "$(code)" = 200 ] && result_pass "before: the host serves release ${sha:0:12} (GET /login/ 200); $(state)" || result_fail "the host does not serve before the drill: HTTP $(code)"
vm_ssh 'cat /proc/sys/fs/protected_regular; stat -c "%a %U:%G %n" /run/lock/clinic-documents.lock; ls -ld /run/lock' | result_block "fs.protected_regular (2 = refuse an O_CREAT open of another account's file in a sticky directory), the lock file's owner and mode, and /run/lock:"

# ---- 1. a failed migration ------------------------------------------------------------------------------------------------
vm_ssh 'sudo cp -p /etc/clinic/migrate.env /root/migrate.env.s11bak && sudo sed -i "s/^CLINIC_DB_MIGRATOR_PASSWORD=.*/CLINIC_DB_MIGRATOR_PASSWORD=wrong-on-purpose/" /etc/clinic/migrate.env'
vm_ssh "sudo bash /opt/clinic-rig/deploy/vm/deploy-release.sh $sha" >"$RIG_HOME/o-deploy-fail.log" 2>&1; rc=$?
tail -6 "$RIG_HOME/o-deploy-fail.log" | cut -c1-220 | result_block "deploy-release.sh with a wrong migrator password (last lines; the bundle was not needed: the release is already built):"
[ "$rc" != 0 ] && result_pass "the deploy exits non-zero when the migration fails (exit $rc)" || result_fail "the deploy exited 0 although the migration cannot have worked"
st="$(state)"; result_info "after the failed deploy: $st"
case "$st" in *"socket-enabled=disabled socket-active=inactive web-active=inactive backup-timer=active cleanup-timer=inactive"*) result_pass "failed migration: the web socket is DISABLED and inactive, web is stopped, the backup timer was started again, the cleanup timer stays stopped" ;; *) result_fail "unexpected state after a failed migration: $st" ;; esac
grep -q "state=failed-not-serving" <(vm_ssh 'sudo cat /var/lib/clinic/release.txt') && result_pass "release.txt says state=failed-not-serving" || result_fail "release.txt does not record the failure: $(vm_ssh 'sudo cat /var/lib/clinic/release.txt' | tr '\n' ' ')"
c1="$(code)"; [ "$c1" != 200 ] && result_pass "the host does not serve (HTTP $c1)" || result_fail "the host still serves after a failed migration"
reboot_vm && result_pass "the VM rebooted and answers ssh again" || { result_fail "the VM did not come back after the reboot"; results_end "-" "-"; exit 1; }
st="$(state)"; result_info "after the reboot: $st"
case "$st" in *"socket-enabled=disabled socket-active=inactive web-active=inactive backup-timer=active cleanup-timer=inactive"*) result_pass "after the reboot the web socket is still disabled, nothing serves the mismatched release, the backup timer is running and the cleanup timer (disabled) is not" ;; *) result_fail "after the reboot: $st" ;; esac
c2="$(code)"; [ "$c2" != 200 ] && result_pass "after the reboot GET /login/ is not served (HTTP $c2)" || result_fail "the host serves after the reboot although the deploy failed"
# GT-05: the lock exists from boot with a fixed owner, and the cleanup (clinic) running first does not stop the backup (root)
vm_ssh 'stat -c "%a %U:%G" /run/lock/clinic-documents.lock' | info_from "lock file after the reboot (made by systemd-tmpfiles, before any job ran)"
vm_ssh 'sudo systemctl start clinic-cleanup.service; systemctl show -p Result --value clinic-cleanup.service' | tail -1 | grep -qx success && result_pass "after the reboot the documents cleanup (as clinic) is the first job to take the lock and succeeds" || result_fail "the cleanup service failed after the reboot: $(vm_ssh 'sudo journalctl -u clinic-cleanup.service -n 4 --no-pager -o cat' | tr '\n' ' ' | cut -c1-240)"
vm_ssh 'sudo clinic-backup' >"$RIG_HOME/o-backup-after-boot.log" 2>&1 && result_pass "and then a backup (as root) takes the same lock and completes: $(tail -1 "$RIG_HOME/o-backup-after-boot.log")" || result_fail "the backup failed after the cleanup ran first: $(tail -2 "$RIG_HOME/o-backup-after-boot.log" | tr '\n' ' ')"

# ---- 2. put the password back, deploy again --------------------------------------------------------------------------------------
vm_ssh 'sudo cp -p /root/migrate.env.s11bak /etc/clinic/migrate.env && sudo rm -f /root/migrate.env.s11bak'
vm_ssh "sudo bash /opt/clinic-rig/deploy/vm/deploy-release.sh $sha" >"$RIG_HOME/o-deploy-ok.log" 2>&1 && result_pass "with the password back the same release deploys and starts" || { result_fail "redeploy failed"; tail -5 "$RIG_HOME/o-deploy-ok.log" | result_block "log:"; }
st="$(state)"; case "$st" in *"socket-enabled=enabled socket-active=active"*"backup-timer=active cleanup-timer=active"*) result_pass "serving again: $st" ;; *) result_fail "state after the good deploy: $st" ;; esac
[ "$(code)" = 200 ] && result_pass "GET /login/ -> 200 after the good deploy" || result_fail "not serving after the good deploy"

# ---- 3. a mistaken restore on the live host --------------------------------------------------------------------------------------
bash "$RIG" offsite >/dev/null 2>&1
newest="$(ls -1 "$RIG_HOME/offsite" | grep '[.]tar[.]age$' | tail -1)"
vm_scp_to "$RIG_HOME/offsite/$newest" /tmp/set.tar.age >/dev/null; vm_scp_to "$RIG_HOME/offsite/$newest.sha256" /tmp/set.tar.age.sha256 >/dev/null
before="$(state)"
vm_ssh 'sudo clinic-restore /tmp/set.tar.age /dev/stdin' < "$KEY" >"$RIG_HOME/o-restore-live.log" 2>&1; rc=$?
tail -2 "$RIG_HOME/o-restore-live.log" | result_block "clinic-restore against the live database:"
after="$(state)"
[ "$rc" != 0 ] && grep -q "refusing: database clinic already has" "$RIG_HOME/o-restore-live.log" && result_pass "a restore onto a database that has tables refuses (exit $rc) before touching anything" || result_fail "restore on a live database: exit $rc"
[ "$before" = "$after" ] && result_pass "and changes nothing: socket and timers are as they were ($after)" || result_fail "the refused restore changed the host: before '$before', after '$after'"
[ "$(code)" = 200 ] && result_pass "the live host kept serving (GET /login/ 200)" || result_fail "the live host stopped serving"

# ---- 4. a restore that fails after the load --------------------------------------------------------------------------------------
vm_ssh 'sudo clinic-wipe-db --yes-destroy-database-clinic --like-the-role-script' >/dev/null
vm_ssh 'sudo chmod 0644 /usr/local/sbin/clinic-verify'      # not executable: the invariant check after the load cannot run
vm_ssh 'sudo clinic-restore /tmp/set.tar.age /dev/stdin' < "$KEY" >"$RIG_HOME/o-restore-fail.log" 2>&1; rc=$?
vm_ssh 'sudo chmod 0755 /usr/local/sbin/clinic-verify'
grep -E "^\[restore|RESTORE" "$RIG_HOME/o-restore-fail.log" | tail -6 | result_block "clinic-restore with the invariant check made unusable (what it did before failing):"
[ "$rc" != 0 ] && result_pass "a restore that fails after the load exits non-zero ($rc)" || result_fail "the failing restore exited 0"
st="$(state)"; result_info "after the failed restore: $st"
case "$st" in *"socket-enabled=disabled socket-active=inactive web-active=inactive backup-timer=inactive cleanup-timer=inactive"*) result_pass "the web socket is DISABLED, web is stopped and the timers are stopped (and disabled: see after the reboot)" ;; *) result_fail "state after a mid-way restore failure: $st" ;; esac
reboot_vm && result_pass "the VM rebooted" || { result_fail "the VM did not come back"; results_end "-" "-"; exit 1; }
st="$(state)"; case "$st" in *"socket-enabled=disabled socket-active=inactive web-active=inactive backup-timer=inactive cleanup-timer=inactive"*) result_pass "after the reboot a half-restored database is still not served and no backup or cleanup runs against it: $st" ;; *) result_fail "after the reboot: $st" ;; esac
c3="$(code)"; [ "$c3" != 200 ] && result_pass "GET /login/ after the reboot is not served (HTTP $c3)" || result_fail "serving a half-restored host"
# recover: /tmp does not survive the reboot, so the set is copied again; wipe and restore properly
vm_scp_to "$RIG_HOME/offsite/$newest" /tmp/set.tar.age >/dev/null; vm_scp_to "$RIG_HOME/offsite/$newest.sha256" /tmp/set.tar.age.sha256 >/dev/null
vm_ssh 'sudo clinic-wipe-db --yes-destroy-database-clinic --like-the-role-script' >/dev/null
vm_ssh 'sudo clinic-restore /tmp/set.tar.age /dev/stdin' < "$KEY" >"$RIG_HOME/o-restore-ok.log" 2>&1 && result_pass "wipe and a proper restore bring the host back" || { result_fail "the proper restore failed"; tail -6 "$RIG_HOME/o-restore-ok.log" | result_block "log:"; }
vm_ssh 'sudo rm -f /tmp/set.tar.age /tmp/set.tar.age.sha256'
st="$(state)"; case "$st" in *"socket-enabled=enabled socket-active=active"*"backup-timer=active cleanup-timer=active"*) result_pass "serving again: $st" ;; *) result_fail "state after the proper restore: $st" ;; esac
[ "$(code)" = 200 ] && result_pass "GET /login/ -> 200" || result_fail "not serving after recovery"
# ---- 5. GU-01: a retry after a failed deploy keeps the restore boundary and the last good release ----------------------------------
A="$(vm_ssh 'cat /srv/clinic/app/RELEASE')"; A12="${A:0:12}"
tree="$(git -C "$RIG_REPO_ROOT" rev-parse 'HEAD^{tree}')"
B="$(git -C "$RIG_REPO_ROOT" -c user.name=drill -c user.email=drill@localhost commit-tree "$tree" -p HEAD -m 'o drill: the same code as HEAD, commit B')"
C="$(git -C "$RIG_REPO_ROOT" -c user.name=drill -c user.email=drill@localhost commit-tree "$tree" -p HEAD -m 'o drill: the same code as HEAD, commit C')"
prot() { vm_ssh 'sudo cat /var/backups/clinic/PROTECTED-SET 2>/dev/null'; }
prev() { vm_ssh "sudo sed -n 's/^previous=//p' /var/lib/clinic/release.txt"; }
nsets() { vm_ssh 'sudo ls -1 /var/backups/clinic/sets | grep -c "[.]tar[.]age$"'; }
protected0="$(prot)"
vm_ssh 'sudo cp -p /etc/clinic/migrate.env /root/migrate.env.s11bak && sudo sed -i "s/^CLINIC_DB_MIGRATOR_PASSWORD=.*/CLINIC_DB_MIGRATOR_PASSWORD=wrong-on-purpose/" /etc/clinic/migrate.env'
shaB="$(ship_commit "$B")"
vm_sudo bash /opt/clinic-rig/deploy/vm/deploy-release.sh "$shaB" >"$RIG_HOME/o-gu1-a.log" 2>&1; rcA=$?
protected1="$(prot)"; sets1="$(nsets)"
dirtyA="$(vm_ssh 'sudo test -e /var/lib/clinic/migration-dirty && echo yes || echo no')"
[ "$dirtyA" = yes ] && result_pass "the failed migration left the migration-dirty marker (the database may differ from the protected set)" || result_fail "no migration-dirty marker after a failed migration"
[ "$rcA" != 0 ] && [ -n "$protected1" ] && [ "$protected1" != "$protected0" ] && result_pass "first attempt of B fails at the migration (exit $rcA) after taking its pre-release set; that set ($protected1) is now the protected restore boundary" || result_fail "first attempt: exit $rcA, protected '$protected0' -> '$protected1'"
vm_sudo bash /opt/clinic-rig/deploy/vm/deploy-release.sh "$shaB" >"$RIG_HOME/o-gu1-b.log" 2>&1; rcB=$?
protected2="$(prot)"; sets2="$(nsets)"; prev2="$(prev)"
[ "$rcB" != 0 ] && [ "$protected2" = "$protected1" ] && [ "$sets2" = "$sets1" ] && result_pass "second attempt of the same commit fails again and takes no new set: the protected set is unchanged ($protected2) and the number of sets is unchanged ($sets2)" || result_fail "second attempt: exit $rcB, protected '$protected1' -> '$protected2', sets $sets1 -> $sets2"
[ "$prev2" = "$A12" ] && result_pass "release.txt still names the release that served before as previous ($prev2), not the failed one" || result_fail "previous after the second attempt is '$prev2', expected $A12"
grep -q "the last attempt ended" "$RIG_HOME/o-gu1-b.log" && result_pass "the deploy says why it took no new set" || result_fail "the retry's output does not say that the last attempt failed"
vm_ssh 'sudo cp -p /root/migrate.env.s11bak /etc/clinic/migrate.env && sudo rm -f /root/migrate.env.s11bak'
shaC="$(ship_commit "$C")"
vm_sudo bash /opt/clinic-rig/deploy/vm/deploy-release.sh "$shaC" >"$RIG_HOME/o-gu1-c.log" 2>&1 && result_pass "a fixed NEW commit C deploys and serves" || { result_fail "deploy of C failed"; tail -5 "$RIG_HOME/o-gu1-c.log" | result_block "log:"; }
prev3="$(prev)"; rel3="$(vm_ssh 'ls /srv/clinic/releases' | tr '\n' ' ')"
[ "$prev3" = "$A12" ] && result_pass "previous is the last good release $A12, not the failed B (${B:0:12})" || result_fail "previous after C is '$prev3', expected $A12"
case "$rel3" in *"$A12"*"${C:0:12}"*|*"${C:0:12}"*"$A12"*) case "$rel3" in *"${B:0:12}"*) result_fail "the failed release B is still on disk: $rel3" ;; *) result_pass "the last good release and C are kept, the failed B was pruned ($rel3)" ;; esac ;; *) result_fail "releases on the host: $rel3" ;; esac
[ "$(prot)" = "$protected1" ] && result_pass "the deploy of C took no pre-release set either: the protected set is still $protected1" || result_fail "the protected set changed to '$(prot)'"
dirtyC="$(vm_ssh 'sudo test -e /var/lib/clinic/migration-dirty && echo yes || echo no')"
[ "$dirtyC" = no ] && result_pass "the successful deploy of C cleared the migration-dirty marker" || result_fail "the marker is still there after a successful deploy"
ok_backups=0
for n in $(seq 1 9); do vm_ssh 'sudo clinic-backup' >/dev/null 2>&1 && ok_backups=$((ok_backups + 1)); sleep 1; done
[ "$ok_backups" = 9 ] && result_pass "nine backups ran and all succeeded" || result_fail "only $ok_backups of nine backups succeeded: the retention test below proves nothing"
vm_ssh "sudo test -f /var/backups/clinic/sets/$protected1" && result_pass "nine later backups (the retention keeps eight) did not delete the protected set" || result_fail "the protected set $protected1 was deleted by the retention"
vm_ssh "sudo ls -1 /var/backups/clinic/sets | grep -c '[.]tar[.]age\$'" | info_from "sets on the host after the nine backups (eight recent and the protected one)"
vm_ssh "sudo test -d /srv/clinic/releases/$A12" && result_pass "rollback-release.sh previous would target a release that served (its directory is on the host)" || result_fail "the last good release is gone"
# ---- 6. GV-01: a failed deploy, a SUCCESSFUL rollback, then another deploy: the restore boundary is the database as it is now ------------
# The runbook's own path: roll back, fix, deploy again. After the rollback the old release serves and takes writes, so the set taken
# before the failed attempt is no longer a boundary and the next deploy must take a new one (not skip it because of a stale marker).
mkc() { git -C "$RIG_REPO_ROOT" -c user.name=drill -c user.email=drill@localhost commit-tree "$tree" -p HEAD -m "$1"; }
D="$(mkc 'o drill: the same code as HEAD, commit D')"; E="$(mkc 'o drill: the same code as HEAD, commit E')"; F="$(mkc 'o drill: the same code as HEAD, commit F')"
marker() { vm_ssh 'sudo test -e /var/lib/clinic/migration-dirty && echo yes || echo no'; }
vm_ssh 'sudo cp -p /etc/clinic/migrate.env /root/migrate.env.s11bak && sudo sed -i "s/^CLINIC_DB_MIGRATOR_PASSWORD=.*/CLINIC_DB_MIGRATOR_PASSWORD=wrong-on-purpose/" /etc/clinic/migrate.env'
prot_before="$(prot)"; shaD="$(ship_commit "$D")"
vm_sudo bash /opt/clinic-rig/deploy/vm/deploy-release.sh "$shaD" >"$RIG_HOME/o-gv1-d.log" 2>&1; rcD=$?
protD="$(prot)"
[ "$rcD" != 0 ] && [ "$protD" != "$prot_before" ] && [ "$(marker)" = yes ] && result_pass "deploy of D after a good deploy takes a new set ($protD) and its migration fails (exit $rcD): marker present" || result_fail "deploy of D: exit $rcD, protected '$prot_before' -> '$protD', marker $(marker)"
vm_ssh 'sudo cp -p /root/migrate.env.s11bak /etc/clinic/migrate.env && sudo rm -f /root/migrate.env.s11bak'
vm_sudo bash /opt/clinic-rig/deploy/vm/rollback-release.sh previous >"$RIG_HOME/o-gv1-rb.log" 2>&1 && result_pass "rollback-release.sh previous succeeds after the failed deploy" || { result_fail "rollback failed"; tail -6 "$RIG_HOME/o-gv1-rb.log" | result_block "log:"; }
st="$(state)"; case "$st" in *"socket-enabled=enabled socket-active=active"*) result_pass "the rolled-back release serves: $st" ;; *) result_fail "after the rollback: $st" ;; esac
[ "$(marker)" = no ] && result_pass "a successful rollback removed the migration marker" || result_fail "the marker is still there after a successful rollback"
vm_ssh 'sudo sed -n "s/^state=//p" /var/lib/clinic/release.txt' | grep -q '^rolled-back-from-' && result_pass "release.txt records the rollback" || result_fail "release.txt after the rollback: $(vm_ssh 'sudo cat /var/lib/clinic/release.txt' | tr '\n' ' ')"
# a marker that a crash left behind a rollback or a success must be ignored too: put one back by hand, as a crash in that window would
vm_ssh 'sudo touch /var/lib/clinic/migration-dirty'
shaE="$(ship_commit "$E")"
vm_sudo bash /opt/clinic-rig/deploy/vm/deploy-release.sh "$shaE" >"$RIG_HOME/o-gv1-e.log" 2>&1 && result_pass "a fixed commit E deploys and serves after the rollback (with a stale marker put back by hand)" || { result_fail "deploy of E failed"; tail -6 "$RIG_HOME/o-gv1-e.log" | result_block "log:"; }
protE="$(prot)"
[ "$protE" != "$protD" ] && [ -n "$protE" ] && result_pass "the deploy after the rollback took a NEW pre-release set ($protE) and protected it, not the stale one ($protD)" || result_fail "protected set after E: '$protE' (before the failed D: '$prot_before', D's: '$protD')"
grep -q "stale migration marker" "$RIG_HOME/o-gv1-e.log" && result_pass "the deploy said it ignored a stale marker" || result_fail "no mention of the stale marker in the deploy output"
grep -q "stays the restore boundary" "$RIG_HOME/o-gv1-e.log" && result_fail "the deploy after the rollback claims the old set stays the boundary" || result_pass "the deploy after the rollback does not claim the old set stays the boundary"
[ "$(marker)" = no ] && result_pass "no marker after the successful deploy of E" || result_fail "marker after E"
vm_ssh "sudo test -s /var/lib/clinic/release.txt && sudo grep -q '^commit=' /var/lib/clinic/release.txt && ! sudo test -e /var/lib/clinic/release.txt.new" && result_pass "release.txt is complete and no temporary file is left (written through the one helper)" || result_fail "release.txt incomplete or a temporary file is left"
# ---- 7. GV-02: --no-start, then the start that the script now names (the same commit again) ---------------------------------------
E12="${E:0:12}"
shaF="$(ship_commit "$F")"
vm_sudo bash /opt/clinic-rig/deploy/vm/deploy-release.sh "$shaF" --no-start >"$RIG_HOME/o-gv2-a.log" 2>&1; rcF=$?
protF="$(prot)"
[ "$rcF" = 0 ] && result_pass "deploy of F --no-start exits 0" || result_fail "deploy of F --no-start exited $rcF"
grep -q "systemctl enable --now clinic-web.socket" "$RIG_HOME/o-gv2-a.log" && result_fail "--no-start still prints a bare systemctl start" || result_pass "--no-start prints no bare start; it names the same deploy again"
st="$(state)"; case "$st" in *"socket-enabled=disabled socket-active=inactive web-active=inactive"*) result_pass "F is not serving after --no-start: $st" ;; *) result_fail "after --no-start: $st" ;; esac
vm_ssh 'sudo grep -q "^state=migrated-not-started" /var/lib/clinic/release.txt' && [ "$(marker)" = yes ] && result_pass "state=migrated-not-started and the marker is kept" || result_fail "after --no-start: state/marker wrong"
[ "$protF" != "$protE" ] && result_pass "the --no-start deploy took its own pre-release set ($protF)" || result_fail "no new set at the --no-start deploy"
vm_sudo bash /opt/clinic-rig/deploy/vm/deploy-release.sh "$shaF" >"$RIG_HOME/o-gv2-b.log" 2>&1 && result_pass "the same commit deployed again (the printed way to start) serves" || { result_fail "the start by redeploy failed"; tail -6 "$RIG_HOME/o-gv2-b.log" | result_block "log:"; }
st="$(state)"; case "$st" in *"socket-enabled=enabled socket-active=active"*) result_pass "serving, socket enabled: $st" ;; *) result_fail "after the start: $st" ;; esac
[ "$(prot)" = "$protF" ] && result_pass "the start took no new set (the protected set is still $protF)" || result_fail "the start changed the protected set to '$(prot)'"
[ "$(prev)" = "$E12" ] && result_pass "previous is $E12, the release that served before F (not F itself, not an older one)" || result_fail "previous is '$(prev)', expected $E12"
[ "$(marker)" = no ] && vm_ssh '! sudo grep -q "^state=" /var/lib/clinic/release.txt' && result_pass "success record written and the marker removed" || result_fail "after the start: marker $(marker) or a state word is left"
vm_ssh "sudo test -d /srv/clinic/releases/$E12" && result_pass "the release that served before F is on disk (the pruning kept it)" || result_fail "the previous release $E12 is gone"
# ---- 8. the restore-boundary path: a failed deploy, then the --no-migrate checkout the runbook names, then a deploy -----------------------
# The marker must survive the checkout (state checked-out-not-migrated is not a state that served) so that a fix-forward deploy
# after it does not replace the protected set with a set of the part-migrated database.
G="$(mkc 'o drill: the same code as HEAD, commit G')"; H="$(mkc 'o drill: the same code as HEAD, commit H')"
vm_ssh 'sudo cp -p /etc/clinic/migrate.env /root/migrate.env.s11bak && sudo sed -i "s/^CLINIC_DB_MIGRATOR_PASSWORD=.*/CLINIC_DB_MIGRATOR_PASSWORD=wrong-on-purpose/" /etc/clinic/migrate.env'
shaG="$(ship_commit "$G")"
vm_sudo bash /opt/clinic-rig/deploy/vm/deploy-release.sh "$shaG" >"$RIG_HOME/o-gv8-g.log" 2>&1; rcG=$?
protG="$(prot)"
[ "$rcG" != 0 ] && [ "$protG" != "$protF" ] && [ "$(marker)" = yes ] && result_pass "deploy of G takes a set ($protG) and its migration fails (exit $rcG): marker present" || result_fail "deploy of G: exit $rcG, protected '$protF' -> '$protG', marker $(marker)"
vm_sudo bash /opt/clinic-rig/deploy/vm/deploy-release.sh "$shaF" --no-migrate >"$RIG_HOME/o-gv8-nm.log" 2>&1 && result_pass "the --no-migrate checkout of the last good release succeeds" || { result_fail "the --no-migrate checkout failed"; tail -6 "$RIG_HOME/o-gv8-nm.log" | result_block "log:"; }
vm_ssh 'sudo grep -q "^state=checked-out-not-migrated" /var/lib/clinic/release.txt' && [ "$(marker)" = yes ] && [ "$(prot)" = "$protG" ] && result_pass "state=checked-out-not-migrated; the marker and the protected set ($protG) are untouched" || result_fail "after the checkout: marker $(marker), protected '$(prot)'"
vm_ssh 'sudo cp -p /root/migrate.env.s11bak /etc/clinic/migrate.env && sudo rm -f /root/migrate.env.s11bak'
shaH="$(ship_commit "$H")"
vm_sudo bash /opt/clinic-rig/deploy/vm/deploy-release.sh "$shaH" >"$RIG_HOME/o-gv8-h.log" 2>&1 && result_pass "a fix-forward deploy of H after the checkout serves" || { result_fail "deploy of H failed"; tail -6 "$RIG_HOME/o-gv8-h.log" | result_block "log:"; }
[ "$(prot)" = "$protG" ] && result_pass "that deploy took no new set: the protected set is still the one taken before the failed migration ($protG), not a set of the part-migrated database" || result_fail "the protected set changed to '$(prot)' (expected $protG)"
grep -q "stays the restore boundary" "$RIG_HOME/o-gv8-h.log" && result_pass "the deploy says the old set stays the boundary" || result_fail "no mention of the boundary in the deploy of H"
[ "$(marker)" = no ] && result_pass "the marker is gone after the successful deploy of H" || result_fail "marker after H"
bash "$RIG" provision "$(git -C "$RIG_REPO_ROOT" rev-parse HEAD)" >"$RIG_HOME/o-reprovision.log" 2>&1 && result_pass "re-provisioned at the current commit so that the allowed hosts and the certificate name the VM's present address ($(cat "$RIG_HOME/vms/$RIG_VM_NAME.ip"))" || result_fail "re-provisioning after the reboots failed"
vm_ssh 'sudo clinic-audit' >"$RIG_HOME/o-audit.txt" 2>&1 && result_pass "clinic-audit passes after the drill" || result_fail "clinic-audit reports FAIL after the drill"
tail -3 "$RIG_HOME/o-audit.txt" | result_block "clinic-audit (tail):"

results_end "A deploy whose migration fails, and a restore that fails after the load, each leave the web socket disabled (not merely stopped), the web process stopped and the cleanup timer stopped (the backup timer is started again after a failed deploy), and the host does not serve after a reboot; the documents lock exists from boot with a fixed owner and the cleanup running first does not prevent a backup; a restore aimed at a live database refuses before changing anything and the host keeps serving; the same release deploys and the data restores properly afterwards." \
"Section 5 uses a migration that fails on authentication, so nothing is ever part-migrated, and commits B and C have the same tree as the one serving: it exercises the bookkeeping (previous, the protected set, pruning, the marker), not a real half-migrated schema; a failed rollback (and the redeploy that recovers from it, GV-06), a failed restore followed by a deploy, a killed script, --no-migrate followed by a deploy, the crash windows around the migration marker (GV-03) and a crash during the write of release.txt (GV-04: the drill only shows a complete file and no leftover temporary one) are covered by reading and by the Opus re-review, not by this drill. Sections 6 and 7 add no real writes between the rollback and the next deploy: what they prove is the bookkeeping (a new set is taken after a rollback, the marker, previous, pruning). The other failing exits (failed check --deploy, collectstatic, health check, audit, rollback health or audit failure) share the same exit trap and were exercised in the other drills (audit failure in h and m) or by reading, not each by a reboot. fs.protected_regular is whatever this Debian 12 image has (the value is in the record); a host with another value was not tried."
