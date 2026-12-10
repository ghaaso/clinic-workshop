# Sourced (not run) by deploy-release.sh and rollback-release.sh: the one place that reads and writes the release record
# (/var/lib/clinic/release.txt) and names the migration marker. Bash, no side effects when sourced.
#
# The record is written through ONE helper (GV-04): a temporary file in the same directory, flushed (`sync`), renamed over the old
# record, and the directory flushed. A crash or a power loss leaves either the old record or the new one, never an empty or half
# written file (the next deploy takes `previous` from this file, so a truncated one would make it take the failed release).
RELEASE_TXT=/var/lib/clinic/release.txt
# exists from just before a migration runs until a deploy has been healthy and audited, a rollback has been audited or a restore has completed
DIRTY=/var/lib/clinic/migration-dirty
# The `state=` words that mean "the last attempt did not end with a release that served" (GU-01, GV-01). A marker is believed only
# together with one of these: a marker left behind after a success or a rollback (a crash in the window before it is removed) is stale.
FAILURE_STATES=" switching failed-not-serving audit-failed-not-serving rolling-back rollback-failed-not-serving migrated-not-started "

# A field of the record; empty (and exit 0) when the file or the field is missing: on a fresh host there is no record yet, and under
# `set -e -o pipefail` a failing `sed` in a command substitution would end the script silently.
rel_field() { { [ -f "$RELEASE_TXT" ] && sed -n "s/^$1=//p" "$RELEASE_TXT" | head -n 1; } || true; }

# New content on standard input.
write_release_txt() {
  local tmp="$RELEASE_TXT.new"
  cat > "$tmp" && [ -s "$tmp" ] && sync "$tmp" && mv -T "$tmp" "$RELEASE_TXT" && sync "$(dirname "$RELEASE_TXT")"
}

# set_state <from> <to>: change the state word when it is <from>; nothing otherwise.
set_state() {
  { [ -f "$RELEASE_TXT" ] && grep -q "^state=$1\$" "$RELEASE_TXT"; } || return 0
  sed "s/^state=$1\$/state=$2/" "$RELEASE_TXT" | write_release_txt
}

is_failure_state() { [[ "$FAILURE_STATES" == *" $1 "* ]]; }
