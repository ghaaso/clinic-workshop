#!/usr/bin/env bash
# Shared helpers for the staging rig scripts (run from Git Bash on the owner's PC).
# Source this file; it sets no shell options of its own beyond the ones the caller chose.
# Everything here is synthetic-only and local: nothing contacts a hosting provider.

RIG_REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
RIG_DEPLOY="$RIG_REPO_ROOT/deploy"
# Machine-local state (base image, VM disks, keys, secrets, bundles). Never inside the repository.
# Not under %LOCALAPPDATA%: Hyper-V could not open disk files there on the S11 machine ("is not an
# existing virtual hard disk file"), while the same files opened from C:\ClinicStagingRig.
RIG_HOME="${RIG_HOME:-C:/ClinicStagingRig}"
RIG_VM_NAME="${RIG_VM_NAME:-clinic-staging}"
RIG_SSH_USER="rig"
RIG_KEY="$RIG_HOME/ssh/rig_ed25519"
RIG_EVIDENCE="${RIG_EVIDENCE:-$RIG_REPO_ROOT/docs/tasks/staging-rig/evidence}"

mkdir -p "$RIG_HOME" "$RIG_HOME/ssh" "$RIG_HOME/bundles" "$RIG_HOME/vms" "$RIG_HOME/secrets"

log() { printf '[%s] %s\n' "$(date +%H:%M:%S)" "$*" >&2; }
die() { log "ERROR: $*"; exit 1; }

# Windows path (C:/...) for a bash path, for tools that are not MSYS-aware.
winpath() { if command -v cygpath >/dev/null 2>&1; then cygpath -m "$1"; else printf '%s' "$1"; fi; }

PS_EXE="${PS_EXE:-powershell.exe}"
ps_file() { # run a PowerShell script file (non-elevated)
  local script="$1"; shift
  "$PS_EXE" -NoProfile -ExecutionPolicy Bypass -File "$(winpath "$script")" "$@"
}
ps_elevated() { # run a PowerShell script file elevated (one UAC prompt), output captured in a log
  local script="$1"; shift
  local line="" a
  for a in "$@"; do
    case "$a" in
      -*) line="$line $a" ;;
      *) line="$line '$(printf '%s' "$a" | sed "s/'/''/g")'" ;;
    esac
  done
  ps_file "$RIG_DEPLOY/host/Invoke-Elevated.ps1" -Script "$(winpath "$script")" -LogDir "$(winpath "$RIG_HOME/elevated-logs")" -ArgLine "$line"
}

vm_ip() { # the staging VM's address on the Hyper-V Default Switch, from the saved state file
  local f="$RIG_HOME/vms/${1:-$RIG_VM_NAME}.ip"
  [ -s "$f" ] || die "no address recorded for ${1:-$RIG_VM_NAME}; run deploy/host/rig.sh up first"
  cat "$f"
}

SSH_OPTS=(-i "$RIG_KEY" -o StrictHostKeyChecking=no -o UserKnownHostsFile="$RIG_HOME/ssh/known_hosts"
  -o LogLevel=ERROR -o ConnectTimeout=10 -o ServerAliveInterval=15 -o BatchMode=yes)
# The host key changes whenever the VM is recreated; the known_hosts file is rig-private and the
# link is the host-only Hyper-V switch, so pinning is not meaningful for this rehearsal VM.
vm_ssh() { local ip; ip="$(vm_ip "${RIG_VM:-$RIG_VM_NAME}")"; ssh "${SSH_OPTS[@]}" "$RIG_SSH_USER@$ip" "$@"; }
vm_sudo() { vm_ssh sudo -n "$@"; }
vm_scp_to() { local ip; ip="$(vm_ip "${RIG_VM:-$RIG_VM_NAME}")"; scp "${SSH_OPTS[@]}" -r "$1" "$RIG_SSH_USER@$ip:$2"; }
vm_scp_from() { local ip; ip="$(vm_ip "${RIG_VM:-$RIG_VM_NAME}")"; scp "${SSH_OPTS[@]}" -r "$RIG_SSH_USER@$ip:$1" "$2"; }

# ---- results files -------------------------------------------------------------------------
# Each drill writes docs/tasks/staging-rig/evidence/<drill>-<UTC stamp>.md : header, one line per
# check (PASS/FAIL/INFO), then "What this proved" and "What this did not prove" sections.
results_begin() { # name, title
  RESULTS_NAME="$1"; RESULTS_STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
  mkdir -p "$RIG_EVIDENCE"
  RESULTS_FILE="$RIG_EVIDENCE/${RESULTS_NAME}-${RESULTS_STAMP}.md"
  RESULTS_FAILS=0
  {
    printf '# %s\n\n' "$2"
    printf -- '- Run (UTC): %s\n' "$RESULTS_STAMP"
    printf -- '- Repository commit under test: %s\n' "$(git -C "$RIG_REPO_ROOT" rev-parse HEAD)"
    printf -- '- Rig script commit: %s; uncommitted changes under deploy/: %s\n' "$(git -C "$RIG_REPO_ROOT" log -1 --format=%h -- deploy)" "$(git -C "$RIG_REPO_ROOT" status --porcelain -- deploy | wc -l | tr -d ' ')"
    printf -- '- VM: %s (%s)\n\n## Checks\n\n' "$RIG_VM_NAME" "$(cat "$RIG_HOME/vms/$RIG_VM_NAME.ip" 2>/dev/null || echo 'no address')"
  } > "$RESULTS_FILE"
  log "results: $RESULTS_FILE"
}
result_pass() { printf -- '- PASS: %s\n' "$*" >> "$RESULTS_FILE"; log "PASS: $*"; }
result_fail() { printf -- '- FAIL: %s\n' "$*" >> "$RESULTS_FILE"; log "FAIL: $*"; RESULTS_FAILS=$((RESULTS_FAILS + 1)); }
info_from() { local v; v="$(cat)"; result_info "$1: $v"; } # label; the value comes from stdin (functions cannot be run through xargs)
result_info() { printf -- '- INFO: %s\n' "$*" >> "$RESULTS_FILE"; log "info: $*"; }
result_block() { # label, then stdin as a fenced block
  printf '\n%s\n\n```text\n' "$1" >> "$RESULTS_FILE"; sed -e '$a\' >> "$RESULTS_FILE"; printf '```\n\n' >> "$RESULTS_FILE"
}
results_end() { # proved text, not-proved text
  {
    printf '\n## What this proved\n\n%s\n\n## What this did not prove\n\n%s\n\n' "$1" "$2"
    printf '## Outcome\n\n%s\n\n- Ended (UTC): %s\n' "$([ "$RESULTS_FAILS" -eq 0 ] && echo "All checks passed." || echo "$RESULTS_FAILS check(s) FAILED.")" "$(date -u +%Y%m%dT%H%M%SZ)"
  } >> "$RESULTS_FILE"
  log "outcome: fails=$RESULTS_FAILS file=$RESULTS_FILE"
  return "$RESULTS_FAILS"
}

# Wait until ssh to the VM works.
wait_ssh() { # timeout seconds
  local deadline=$(( $(date +%s) + ${1:-300} ))
  until vm_ssh true 2>/dev/null; do
    [ "$(date +%s)" -lt "$deadline" ] || return 1
    sleep 5
  done
}

# Ship a git commit to the VM as a bundle and check it out in the application directory.
# usage: ship_commit <commit-ish> -> prints the full sha. The bundle holds all of HEAD's history
# plus the named commit, so a later upgrade only needs `git fetch` from a newer bundle.
ship_commit() {
  local want="$1" sha bundle ref
  sha="$(git -C "$RIG_REPO_ROOT" rev-parse "$want^{commit}")" || die "unknown commit $want"
  ref="refs/rig/deploy-${sha:0:12}"
  bundle="$RIG_HOME/bundles/clinic-${sha:0:12}.bundle"
  if [ ! -s "$bundle" ]; then
    git -C "$RIG_REPO_ROOT" update-ref "$ref" "$sha"
    git -C "$RIG_REPO_ROOT" bundle create "$(winpath "$bundle")" "$ref" >/dev/null 2>&1       || { git -C "$RIG_REPO_ROOT" update-ref -d "$ref"; die "git bundle create failed for $sha"; }
    git -C "$RIG_REPO_ROOT" update-ref -d "$ref"
  fi
  vm_scp_to "$bundle" "/tmp/clinic.bundle" >/dev/null
  printf '%s' "$sha"
}

# The application's sign-in throttle (identity D01-23) counts wrong passwords against the client address: 20 pause the address for
# every source that is not a known device. Drills that send wrong passwords from this PC (the proxy limit, the security probe) can
# leave it paused, and then every later sign-in from the PC is refused. This clears it; the PC is the only client of the rig.
rig_unlock_my_address() {
  local addr
  addr="$(vm_ssh "sudo grep ' POST /login/ ' /var/log/nginx/clinic-access.log | grep -v '^127[.]0[.]0[.]1 ' | tail -1 | cut -d' ' -f1" 2>/dev/null)"
  if [ -n "$addr" ]; then vm_ssh "sudo -n clinic-manage unlock_address $addr --reason 'rig drill: clear the PC address pause'" >/dev/null 2>&1 || true; fi
}
