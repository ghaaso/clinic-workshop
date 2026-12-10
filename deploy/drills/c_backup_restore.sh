#!/usr/bin/env bash
# Drill (c): backup and restore (T15 core). Take a recovery set from the running VM with the scheduled
# backup unit, copy it to the PC (the "offsite" copy for this rehearsal), build a SECOND fresh VM,
# provision it, check out the same commit WITHOUT migrating, restore the set there with the custodian's
# recovery key, start the application, and compare row fingerprints and invariants with the source.
#   deploy/drills/c_backup_restore.sh
# Precondition: a provisioned, seeded VM (drill a). Needs about 2 GB more RAM for the second VM.
set -uo pipefail
. "$(dirname "$0")/../lib/common.sh"
RIG="$RIG_DEPLOY/host/rig.sh"
# C_TARGET=fresh (default): build a second fresh VM and restore there (needs a UAC prompt for the VM).
# C_TARGET=wiped: no new VM; the source host's database is dropped and recreated empty and the documents
# root emptied, then the set is restored in place (the plan allows "a second fresh VM or a wiped one").
TARGET="${C_TARGET:-fresh}"
SRC="$RIG_VM_NAME"; DST="${RIG_VM_NAME}-restore"; [ "$TARGET" = wiped ] && DST="$SRC"
results_begin "c_backup_restore_$TARGET${C_VOLUME_DOCS:+_volume}" "Drill (c, $TARGET target${C_VOLUME_DOCS:+, at volume: $C_VOLUME_DOCS documents}): backup on $SRC, restore into $DST"

# ---- the world must exist, and the logins file must match the database ----------------------------------------------------
# (an earlier drill may have wiped and reseeded: reissue the synthetic passwords so the sign-in check below is meaningful)
bash "$RIG" seed identity,catalogue,purchasing,stock,issues,finance,pay small --reissue-logins >"$RIG_HOME/c-seed.log" 2>&1 && result_pass "synthetic world present (all layers, logins reissued)" || result_fail "seeding the world failed"
sleep 62   # an authenticator code works once per 30-second step
# C_VOLUME_DOCS=N: grow the database to N documents through the application's own services first (the volume layer of the seeder), so
# that the backup, the wipe and the restore below, with every check of the current scripts, run on a database of that size.
if [ -n "${C_VOLUME_DOCS:-}" ]; then
  tv=$(date +%s)
  bash "$RIG" seed identity,catalogue,finance,volume small --volume-items "${C_VOLUME_ITEMS:-5000}" --volume-batches-per-item 4 --volume-docs "$C_VOLUME_DOCS" >"$RIG_HOME/c-volume.log" 2>&1
  vm_ssh 'sudo -u postgres psql -d clinic -qAtc "ANALYZE"' >/dev/null
  rows="$(vm_ssh "sudo -u postgres psql -d clinic -Atc \"select sum(n_live_tup)::bigint from pg_stat_user_tables\"")"
  docs="$(vm_ssh "sudo -u postgres psql -d clinic -Atc \"select count(*) from clinic_operations_posteddocument\"")"
  size="$(vm_ssh "sudo -u postgres psql -d clinic -Atc \"select pg_size_pretty(pg_database_size('clinic'))\"")"
  [ "${docs:-0}" -ge "$C_VOLUME_DOCS" ] 2>/dev/null && result_pass "database grown to volume in $(( $(date +%s) - tv )) s: $docs posted documents, $rows live rows, $size" || result_info "volume seeding stopped short of the request: $docs posted documents, $rows live rows, $size (see c-volume.log)"
  sleep 35
fi

# ---- make sure there is something to lose: a staged+attached document and a row fingerprint ----
# The synthetic world has no attachments, so plant three files shaped like the application's own (a 32-hex
# name in a two-character shard directory, mode 0444, owner clinic) to make the documents leg of the
# restore non-vacuous. They have no database rows; the application's orphan cleanup only removes them
# after the staging lifetime.
vm_ssh 'for n in 1 2 3; do k=$(printf "%032x" $((n * 7919))); d=/var/lib/clinic/documents/${k:0:2}; sudo -u clinic mkdir -p "$d"; head -c $((n * 40000)) /dev/urandom | sudo -u clinic tee "$d/$k" >/dev/null; sudo -u clinic chmod 0444 "$d/$k"; done'
vm_ssh 'sudo find /var/lib/clinic/documents -type f | wc -l' | info_from "documents files on the source before backup (three planted, none attached)"
doc_manifest() { # modes, owners and sha256 of every file under the documents root of the machine named by $1
  RIG_VM="$1" vm_ssh 'sudo find /var/lib/clinic/documents -type f -exec stat -c "%a %U:%G %n" {} + | sort; sudo find /var/lib/clinic/documents -type f -exec sha256sum {} + | sort -k2'
}
vm_ssh 'sudo clinic-python /opt/clinic-rig/deploy/vm/files/make_attachment.py' 2>&1 | info_from "a real attachment (row and file) made through the application for the restore to carry"
vm_ssh 'sudo clinic-python /opt/clinic-rig/deploy/vm/files/verify_attachments.py' 2>&1 | tail -1 | info_from "attachments on the source before the backup"
src_files="$(doc_manifest "$SRC")"
vm_ssh 'sudo clinic-verify --fingerprint row' > "$RIG_HOME/fp-src.json" 2>/dev/null && result_pass "source invariants hold; row fingerprint taken" || result_fail "source fingerprint failed"

# ---- scheduled backup: run the timer's unit now ------------------------------------------------
t0=$(date +%s)
vm_ssh 'sudo systemctl start clinic-backup.service && sudo journalctl -u clinic-backup.service -n 5 --no-pager -o cat' | result_block "clinic-backup.service run:"
set_name=$(vm_ssh 'sudo bash -c "ls -1 /var/backups/clinic/sets/*.tar.age | tail -1"')
[ -n "$set_name" ] && result_pass "recovery set written: $set_name in $(( $(date +%s) - t0 )) s" || { result_fail "no recovery set produced"; results_end "-" "-"; exit 1; }
vm_ssh "sudo cat /var/lib/clinic/last-backup.json; sudo ls -l /var/backups/clinic/sets/ | tail -4; sudo cat /etc/clinic/backup-recipients.txt; sudo ls /etc/clinic" | result_block "Backup record, set listing and the recipient file (only the public key is on the VM, so it cannot decrypt its own set):"
vm_ssh "systemctl list-timers clinic-backup.timer --no-pager | head -3" | result_block "Timer:"
backup_bytes=$(vm_ssh "sudo stat -c %s '$set_name'")
# pull the set to the PC = the offsite copy of this rehearsal (a stand-in: no cloud account, no independent store)
mkdir -p "$RIG_HOME/offsite"; local_set="$RIG_HOME/offsite/$(basename "$set_name")"
RIG_VM_NAME="$SRC" bash "$RIG_DEPLOY/host/offsite-pull.sh" >/dev/null 2>&1
[ -s "$local_set" ] && (cd "$RIG_HOME/offsite" && sha256sum -c "$(basename "$local_set").sha256" >/dev/null) && result_pass "set pulled to the PC by offsite-pull.sh and its hash verified ($backup_bytes bytes)" || result_fail "offsite copy missing or hash mismatch"
cat "$RIG_HOME/offsite/STATE.json" | result_block "Offsite state record on the PC (what the watcher compares with the 4-hour limit):"
# the set must not be readable without the key
if MSYS_NO_PATHCONV=1 docker run --rm -i debian@sha256:99c0b25c46d0214d5a2091092e7908907dcaecd6a962cde0ac700acee222b6f3 sh -c 'apt-get update -qq >/dev/null; apt-get install -y -qq age >/dev/null; cat > /s.age; age -d /s.age >/dev/null 2>&1' < "$local_set"; then result_fail "set decrypts without the recovery key"; else result_pass "set does not decrypt without the recovery key (age)"; fi
backup_done=$(date +%s)

# ---- destroy nothing yet: build the second machine ----------------------------------------------
commit=$(vm_ssh 'cat /srv/clinic/app/RELEASE')
t_restore0=$(date +%s)
if [ "$TARGET" = wiped ]; then
  vm_ssh 'sudo clinic-wipe-db --yes-destroy-database-clinic --like-the-role-script; sudo rm -f /var/lib/clinic/rig/logins.json' && result_pass "target wiped: database dropped and recreated empty as the init script makes it, documents root emptied" || result_fail "wiping the target failed"
else
RIG_VM_NAME="$DST" bash "$RIG" up >"$RIG_HOME/last-up-restore.log" 2>&1 && result_pass "second fresh VM $DST created ($(( $(date +%s) - t_restore0 )) s)" || { result_fail "creating $DST failed"; tail -10 "$RIG_HOME/last-up-restore.log" | result_block "log:"; results_end "-" "-"; exit 1; }
t1=$(date +%s)
# provision = system install only: deploy with --no-migrate so the restored dump brings the schema
(
  export RIG_VM_NAME="$DST"
  . "$RIG_DEPLOY/lib/common.sh"
  sha="$(ship_commit "$commit")"
  # ship rig files and provision (same as rig.sh provision but without deploying)
  vm_ssh 'sudo rm -rf /opt/clinic-rig/deploy; sudo install -d -m 0755 -o rig /opt/clinic-rig /opt/clinic-rig/deploy'
  tar -C "$RIG_DEPLOY" --exclude=drills --exclude=host -cf - . | vm_ssh 'tar -C /opt/clinic-rig/deploy -xf -'
  git -C "$RIG_REPO_ROOT" show "$sha:docker/postgres/init/10-clinic-roles.sh" | vm_ssh 'cat > /opt/clinic-rig/10-clinic-roles.sh'
  vm_ssh 'sudo chmod -R a+rX /opt/clinic-rig; sudo chmod +x /opt/clinic-rig/deploy/vm/*.sh /opt/clinic-rig/deploy/vm/files/clinic-* /opt/clinic-rig/deploy/vm/files/sampler.sh; sudo sed -i "s/\r$//" /opt/clinic-rig/deploy/vm/*.sh /opt/clinic-rig/deploy/vm/files/* /opt/clinic-rig/10-clinic-roles.sh'
  ip="$(vm_ip "$DST")"
  vm_ssh "cat > /tmp/provision.env && sudo install -m 0600 /tmp/provision.env /opt/clinic-rig/provision.env && rm /tmp/provision.env" <<EOF
CLINIC_ALLOWED_HOSTS='$ip,$DST,$DST.mshome.net,localhost'
CLINIC_TIME_ZONE='Asia/Karachi'
CLINIC_CURRENCY_CODE='PKR'
CLINIC_CURRENCY_EXPONENT='2'
WEB_WORKERS='${WEB_WORKERS:-2}'
BACKUP_RECIPIENT='$(cat "$RIG_HOME/secrets/recovery.pub")'
MANAGEMENT_SOURCE='172.16.0.0/12,192.168.0.0/16'   # both private blocks Hyper-V's NAT picks from: it changed from the first to the second at a PC reboot and locked ssh out
EOF
  vm_sudo bash /opt/clinic-rig/deploy/vm/provision.sh
  vm_sudo bash /opt/clinic-rig/deploy/vm/deploy-release.sh "$sha" --no-migrate
) >"$RIG_HOME/last-provision-restore.log" 2>&1 && result_pass "$DST provisioned and code checked out, not migrated ($(( $(date +%s) - t1 )) s)" || { result_fail "provisioning $DST failed"; tail -20 "$RIG_HOME/last-provision-restore.log" | result_block "log:"; results_end "-" "-"; exit 1; }
fi

# ---- restore with the custodian's key ---------------------------------------------------------------
t2=$(date +%s)
(
  export RIG_VM_NAME="$DST"; . "$RIG_DEPLOY/lib/common.sh"
  vm_scp_to "$local_set" /tmp/set.tar.age; vm_scp_to "$local_set.sha256" /tmp/set.tar.age.sha256
  # The custodian's key goes over the ssh channel's standard input to age and is never written to the VM's disk.
  vm_ssh 'sudo clinic-restore /tmp/set.tar.age /dev/stdin' < "$RIG_HOME/secrets/recovery.key"
) >"$RIG_HOME/last-restore.log" 2>&1 && result_pass "restore completed in $(( $(date +%s) - t2 )) s (decrypt, pg_restore as clinic_migrator, documents, start)" || { result_fail "restore failed"; tail -20 "$RIG_HOME/last-restore.log" | result_block "log:"; }
cat "$RIG_HOME/last-restore.log" | grep -E "^\[restore" | result_block "Restore phases:"
restore_done=$(date +%s)
result_info "measured: backup $((backup_done - t0)) s including the copy to the PC and the key check; from 'nothing' (no second VM) to restored and serving: $((restore_done - t_restore0)) s = $(( (restore_done - t_restore0) / 60 )) min (RTO target in the plan: 8 h. This figure covers only the restore steps on a host that already exists; in the wiped variant it is NOT an RTO, which would add building and provisioning a replacement host, fetching the set offsite and the custodian's key; RPO is the backup interval, 3 h, if the timer fires: timer state is checked in drill a)"

# ---- verify on the restored machine ---------------------------------------------------------------
(
  export RIG_VM_NAME="$DST"; . "$RIG_DEPLOY/lib/common.sh"
  vm_ssh 'sudo clinic-verify --fingerprint row' > "$RIG_HOME/fp-dst.json"
) 2>/dev/null && result_pass "restored database: invariants hold (verify_projections, journal balance)" || result_fail "restored database invariants failed"
uv run --project "$RIG_REPO_ROOT" python "$RIG_DEPLOY/drills/lib/compare_fingerprints.py" "$RIG_HOME/fp-src.json" "$RIG_HOME/fp-dst.json" restore > "$RIG_HOME/compare-restore.txt"
while IFS= read -r line; do case "$line" in PASS:*) result_pass "${line#PASS: }";; FAIL:*) result_fail "${line#FAIL: }";; *) result_info "${line#INFO: }";; esac; done < "$RIG_HOME/compare-restore.txt"
(
  export RIG_VM_NAME="$DST"; . "$RIG_DEPLOY/lib/common.sh"
  echo "documents files: $(vm_ssh 'sudo find /var/lib/clinic/documents -type f | wc -l')"
  echo "documents root: $(vm_ssh 'sudo stat -c "%U:%G %a" /var/lib/clinic/documents')"
  echo "sample file: $(vm_ssh 'sudo find /var/lib/clinic/documents -type f | head -1 | xargs -r sudo stat -c "%U:%G %a %s"')"
  echo "table owners other than clinic_migrator: $(vm_ssh "sudo -u postgres psql -d clinic -Atc \"select count(*) from pg_tables where schemaname='public' and tableowner<>'clinic_migrator'\"")"
  echo "runtime grants on a clinic table: $(vm_ssh "sudo -u postgres psql -d clinic -Atc \"select string_agg(privilege_type, ',' order by privilege_type) from information_schema.role_table_grants where grantee='clinic_runtime' and table_name='clinic_finance_journal'\"")"
  echo "runtime role TEMPORARY on the database (the source had it revoked by operations 0002): $(vm_ssh "sudo -u postgres psql -Atc \"select has_database_privilege('clinic_runtime','clinic','TEMPORARY')\"")"
  echo "migrations plan: $(vm_ssh 'sudo clinic-manage-migrate migrate --database migrator --plan 2>&1 | tail -1')"
  echo "sign-in page: $(curl -ks -o /dev/null -w '%{http_code}' "https://$(vm_ip "$DST")/login/")"
) | result_block "Restored machine:"
dst_files="$(doc_manifest "$DST")"
printf '%s
' "$dst_files" | result_block "Documents manifest on the restored machine (mode owner:group path, then sha256):"
[ -n "$src_files" ] && [ "$src_files" = "$dst_files" ] && result_pass "documents root identical by mode, owner and sha256 ($(printf '%s\n' "$src_files" | grep -cE '^[0-7]{3,4} ') files: one stat line and one hash line each in the manifest)" || result_fail "documents differ between source and restore"
# the restored logins work: sign in as a synthetic clerk on the restored machine
dst_ip=$(vm_ip "$DST")
for _ in $(seq 1 30); do curl -ksf --max-time 10 -o /dev/null "https://$dst_ip/login/" && break; sleep 1; done   # gunicorn starts on the first request after the socket
user=$(uv run --project "$RIG_REPO_ROOT" python -c "import json,sys; d=json.load(open(sys.argv[1])); a=d['accounts']; a=a if isinstance(a,list) else [dict(username=k,**v) for k,v in a.items()]; p=[x for x in a if not x.get('totp_secret')][0]; print(p['username']+' '+p['password'])" "$RIG_HOME/secrets/$SRC.logins.json")
set -- $user
jar=$(mktemp); tok=$(curl -ks -c "$jar" "https://$dst_ip/login/" | grep -o 'name="csrfmiddlewaretoken" value="[^"]*"' | head -1 | cut -d'"' -f4)
code=$(curl -ks -b "$jar" -c "$jar" -o /dev/null -w '%{http_code}' -e "https://$dst_ip/login/" -d "csrfmiddlewaretoken=$tok&username=$1&password=$2" "https://$dst_ip/login/"); rm -f "$jar"
[ "$code" = 302 ] && result_pass "a synthetic account from the source signs in on the restored machine (302 after POST /login/)" || result_fail "sign-in on the restored machine -> $code"

(export RIG_VM_NAME="$DST"; . "$RIG_DEPLOY/lib/common.sh"; vm_ssh 'sudo clinic-python /opt/clinic-rig/deploy/vm/files/verify_attachments.py') > "$RIG_HOME/c-attach.txt" 2>&1; attach_rc=$?
if [ "$attach_rc" = 0 ] && tail -1 "$RIG_HOME/c-attach.txt" | grep -qE "^attachments checked: [1-9][0-9]*; problems: 0$"; then result_pass "every attachment row has its file with the recorded hash on the restored host: $(tail -1 "$RIG_HOME/c-attach.txt")"; else result_fail "attachment check on the restored host: $(tail -2 "$RIG_HOME/c-attach.txt" | tr '\n' ' ')"; fi
# ---- S11 additions: audit, grants, replay of idempotent postings, hidden documents, heartbeat -------------------------
(export RIG_VM_NAME="$DST"; . "$RIG_DEPLOY/lib/common.sh"; vm_ssh 'sudo clinic-audit') > "$RIG_HOME/c-audit.txt" 2>&1 && result_pass "clinic-audit on the restored host passes (modes, owners, roles, listeners, timers, verify_grants --production)" || result_fail "clinic-audit on the restored host reports FAIL lines"
result_block "clinic-audit on the restored host:" < "$RIG_HOME/c-audit.txt"
grep -E "TEMPORARY" "$RIG_HOME/c-audit.txt" | head -2 | result_block "The F-S11-2 check on the restored host:"
(export RIG_VM_NAME="$DST"; . "$RIG_DEPLOY/lib/common.sh"
 [ "$DST" != "$SRC" ] && cp "$RIG_HOME/secrets/$SRC.logins.json" "$RIG_HOME/secrets/$DST.logins.json"
 # The wipe removed the seeder's own copy of the logins on the host, so the replay below would write a logins file WITHOUT passwords
 # to the PC (it finds the accounts already there); the next drill would then have nothing to sign in with (GT-02). --reissue-logins
 # gives the accounts fresh passwords and keeps the file usable. Postings are untouched by it.
 bash "$RIG" seed identity,catalogue,purchasing,stock,issues,finance,pay small --reissue-logins) > "$RIG_HOME/c-replay.txt" 2>&1
grep -E "^layer" "$RIG_HOME/c-replay.txt" | result_block "Replay of every idempotent posting of the seed on the restored host (created must be empty for postings):"
if [ "$(grep -cE "^layer [a-z]+: ok" "$RIG_HOME/c-replay.txt")" != 7 ]; then result_fail "the replay did not complete: fewer than the seven expected layer lines (see c-replay.txt)"
elif grep -E "^layer (finance|pay|stock|purchasing|issues)" "$RIG_HOME/c-replay.txt" | grep -qE "created=\{[^}]+\}"; then result_fail "a keyed posting was created again after the restore: an idempotency record was lost"; else result_pass "the idempotency records survived: every keyed posting of the seed was found, none was posted again (created={} for the stock, issues, finance and pay layers)"; fi
vm_ssh_dst() { ( export RIG_VM_NAME="$DST"; . "$RIG_DEPLOY/lib/common.sh"; vm_ssh "$@" ); }
vm_ssh_dst 'sudo systemctl start clinic-health.service; sudo cat /var/lib/clinic-heartbeat/health.json' | result_block "Heartbeat document on the restored host:"
if [ "$DST" != "$SRC" ]; then result_info "the full security probe was not re-run against the restored host in this drill; run: RIG_VM_NAME=$DST deploy/drills/g_security_probe.sh (hidden-document and pay-restriction checks)"; else result_info "wiped target: re-run deploy/drills/g_security_probe.sh for the hidden-document and pay-restriction checks (drill g)"; fi

# ---- what a wiped original would need ----------------------------------------------------------------
[ "$TARGET" = wiped ] && result_info "wiped-target variant: nothing of the application code or the operating system was rebuilt; the stronger fresh-VM variant (C_TARGET=fresh) needs one UAC prompt and was not completed in this session" || result_info "the source VM was not destroyed by this drill (it is still needed by the other drills); the restore target was a separate fresh VM, which is the stronger case (nothing of the original survives)"
result_info "remove the restore VM with: RIG_VM_NAME=$DST deploy/host/rig.sh down"

results_end "The scheduled backup unit produces an age-encrypted recovery set (custom-format dump, roles without passwords, the documents root, a manifest with hashes, commit, migrations and versions); the set is unreadable without the custodian's key, which the VM does not hold; $([ "$TARGET" = wiped ] && echo "a wiped target (database dropped and recreated empty as the init script makes it, documents root emptied; the host, operating system and application code were NOT rebuilt) restores it" || echo "a second fresh VM provisioned by the same scripts restores it") as the migrator role, after which every table matches the source by row count and row md5, the documents match by sha256 with the provisioned ownership and mode, the invariants hold, no table has another owner, no migration is pending, and a synthetic account signs in. Backup and restore durations were measured." \
"Offsite storage (no R2, no cloud: the PC held the copy). Restore of a set older than the current schema (upgrade-after-restore is drill b's territory). Point-in-time recovery or WAL. Retention and lock behaviour at a provider. Post-backup reconciliation of paper slips. The 3-hour RPO is the timer's schedule, not a measured loss window."
