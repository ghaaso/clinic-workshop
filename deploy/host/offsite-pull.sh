#!/usr/bin/env bash
# The REHEARSAL "offsite" copy: pull every recovery set the VM has made and not yet been copied to this PC
# (RIG_HOME/offsite), verify each set's SHA-256 on arrival, and write RIG_HOME/offsite/STATE.json with the
# newest set and its completion time. This PC is a stand-in for the independent object store the plan
# proposes (an R2 bucket, written by the VM with a write-only token and never reachable from the VM's own
# credentials for deletion): the rehearsal proves the pull, the hash check and the age bookkeeping, NOT an
# independent provider, retention locks, or that the copy survives the loss of this PC.
#   deploy/host/offsite-pull.sh [--keep N]       (default keeps every set pulled; --keep prunes the PC copy)
set -euo pipefail
. "$(dirname "$0")/../lib/common.sh"
dest="$RIG_HOME/offsite"; mkdir -p "$dest"
keep=0; [ "${1:-}" = "--keep" ] && keep="${2:?count}"
pulled=0
while IFS= read -r name; do
  [ -n "$name" ] || continue
  if [ ! -s "$dest/$name" ] || [ ! -s "$dest/$name.sha256" ]; then
    # </dev/null: ssh would otherwise swallow the rest of the name list this loop is reading (a bug found in drill j,
    # where only the first set was pulled and a restore ran from an old one)
    vm_ssh "sudo cat '/var/backups/clinic/sets/$name'" </dev/null > "$dest/$name.part"
    vm_ssh "sudo cat '/var/backups/clinic/sets/$name.sha256'" </dev/null > "$dest/$name.sha256"
    mv "$dest/$name.part" "$dest/$name"
    pulled=$((pulled + 1))
  fi
  (cd "$dest" && sha256sum -c "$name.sha256" >/dev/null) || { rm -f "$dest/$name" "$dest/$name.sha256"; die "hash mismatch on arrival: $name (discarded)"; }
done < <(vm_ssh 'sudo ls -1 /var/backups/clinic/sets 2>/dev/null | grep "\.tar\.age$"')
newest="$(ls -1 "$dest"/*.tar.age 2>/dev/null | tail -1 | xargs -r basename)"
[ -n "$newest" ] || die "no recovery set on this PC"
completed="$(vm_ssh 'sudo cat /var/lib/clinic/last-backup.json' | sed -n 's/.*"completed_utc":"\([^"]*\)".*/\1/p')"
stamp="${newest%.tar.age}"; newest_utc="${stamp:0:4}-${stamp:4:2}-${stamp:6:2}T${stamp:9:2}:${stamp:11:2}:${stamp:13:2}Z"
printf '{"newest_set":"%s","newest_set_utc":"%s","vm_completed_utc":"%s","pulled_utc":"%s","sets_on_this_pc":%s,"note":"rehearsal offsite: this PC, not an independent provider"}
'   "$newest" "$newest_utc" "$completed" "$(date -u +%FT%TZ)" "$(ls -1 "$dest"/*.tar.age | wc -l | tr -d ' ')" > "$dest/STATE.json"
if [ "$keep" -gt 0 ]; then ls -1 "$dest"/*.tar.age | head -n -"$keep" | while read -r f; do rm -f "$f" "$f.sha256"; done; fi
log "offsite (this PC): pulled $pulled new set(s); newest $newest (VM completed $completed)"
