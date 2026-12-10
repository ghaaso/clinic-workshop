#!/usr/bin/env bash
# Drill (g): security probe of the staging rig under the production settings.
# A PROBE, not an exploit: bounded, ordinary requests to the rig VM only; no fuzzing, no bypass
# attempts, at most 12 wrong passwords for one synthetic throwaway account. Run from Git Bash:
#
#   deploy/drills/g_security_probe.sh [--dry-run] [--persona USER] [--skip-ratelimit] [--no-matrix]
#                                     [--host-header NAME] [--base-url URL] [--sections 1,2,...]
#
# --dry-run (or RIG_PROBE_DRY=1) prints the planned requests and VM commands and sends nothing;
# it needs neither the VM nor the logins file. Results: docs/tasks/staging-rig/evidence/
# g_security_probe-<UTC stamp>.md. A FAIL line is a gap against the plan or the application's own
# settings (see "What the application lacks"), not a script error; script problems appear as INFO
# "ERROR"/"NOT RUN" lines.
set -uo pipefail
. "$(dirname "$0")/../lib/common.sh"

DRY="${RIG_PROBE_DRY:-0}"
PERSONA="" HOST_HEADER="" BASE_URL="" SECTIONS="" SKIP_RL=0 NO_MATRIX=0
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY=1 ;;
    --persona) PERSONA="${2:?--persona needs a username}"; shift ;;
    --host-header) HOST_HEADER="${2:?--host-header needs a name}"; shift ;;
    --base-url) BASE_URL="${2:?--base-url needs a URL}"; shift ;;
    --sections) SECTIONS="${2:?--sections needs a list}"; shift ;;
    --skip-ratelimit) SKIP_RL=1 ;;
    --no-matrix) NO_MATRIX=1 ;;
    -h|--help) sed -n '2,13p' "$0"; exit 0 ;;
    *) die "unknown argument: $1" ;;
  esac
  shift
done

PROBE="$RIG_DEPLOY/drills/g_security/probe.py"
[ -s "$PROBE" ] || die "missing $PROBE"
THROWAWAY="syn-probe-throwaway"
LOGINS="$RIG_HOME/secrets/$RIG_VM_NAME.logins.json"
TOTP_SCRIPT="$RIG_DEPLOY/world/totp.py"

# --- a Python 3.13 (the probe is stdlib-only; 3.10+ is enough) -------------------------------------
find_python() {
  local c
  if [ -n "${RIG_PYTHON:-}" ]; then printf '%s' "$RIG_PYTHON"; return 0; fi
  for c in python3 python; do
    if command -v "$c" >/dev/null 2>&1 && "$c" -I -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1; then
      printf '%s' "$c"; return 0
    fi
  done
  if command -v uv >/dev/null 2>&1; then
    c="$(uv python find 3.13 2>/dev/null | tail -n 1)"
    if [ -n "$c" ] && "$c" -I -c 'import sys' >/dev/null 2>&1; then printf '%s' "$c"; return 0; fi
    c="$(ls -d "${APPDATA:-$HOME}"/uv/python/cpython-3.1[3-9]*/python.exe 2>/dev/null | head -n 1)"
    if [ -n "$c" ]; then printf '%s' "$c"; return 0; fi
  fi
  return 1
}
PY="$(find_python)" || die "no Python 3.10+ found (set RIG_PYTHON, or install one with: uv python install 3.13)"
export PYTHONUTF8=1 PYTHONIOENCODING=utf-8

# --- base URL ----------------------------------------------------------------------------------
if [ -z "$BASE_URL" ]; then
  if [ "$DRY" = 1 ]; then
    ip="$(vm_ip 2>/dev/null)" || ip="192.0.2.10"   # TEST-NET-1 placeholder: nothing is sent in a dry run
  else
    ip="$(vm_ip)" || die "the VM address is unknown; run deploy/host/rig.sh up first"
  fi
  BASE_URL="https://$ip"
fi

ARGS=(--base-url "$BASE_URL" --common-sh "$(winpath "$RIG_DEPLOY/lib/common.sh")" --bash "$(winpath "${BASH:-bash}")" --throwaway-user "$THROWAWAY")
[ -s "$LOGINS" ] && ARGS+=(--logins "$(winpath "$LOGINS")")
[ -s "$TOTP_SCRIPT" ] && ARGS+=(--totp-script "$(winpath "$TOTP_SCRIPT")")
[ -n "$PERSONA" ] && ARGS+=(--persona "$PERSONA")
[ -n "$HOST_HEADER" ] && ARGS+=(--host-header "$HOST_HEADER")
[ -n "$SECTIONS" ] && ARGS+=(--sections "$SECTIONS")
[ "$SKIP_RL" = 1 ] && ARGS+=(--skip-ratelimit)
[ "$NO_MATRIX" = 1 ] && ARGS+=(--no-matrix)

# --- dry run: print the plan, touch nothing ------------------------------------------------------
if [ "$DRY" = 1 ]; then
  log "DRY RUN: nothing is sent; no results file is written"
  [ -s "$LOGINS" ] || log "note: $LOGINS does not exist yet (authenticated steps will use a placeholder persona)"
  exec "$PY" -I "$(winpath "$PROBE")" "${ARGS[@]}" --dry-run
fi

[ -s "$LOGINS" ] || log "warning: $LOGINS is missing; authenticated checks will be skipped (the world seeder writes it)"

results_begin "g_security_probe" "Drill G: security probe against the production settings"
rig_unlock_my_address   # an earlier drill may have left this PC's address paused by the sign-in throttle
{
  printf -- '- Target: %s (self-signed TLS, port 443 only; nginx adds no security headers of its own)\n' "$BASE_URL"
  printf -- '- Throwaway account for the lockout check: %s (catalogue.read only; unlocked afterwards)\n' "$THROWAWAY"
  printf -- '- Personas available: %s\n' "$( [ -s "$LOGINS" ] && echo "logins file present" || echo "none (logins file missing)")"
  printf -- '- Severity key: P1 exploitable or data-exposing now; P2 real gap against the plan; P3 hardening. P1/P2 are reported as FAIL, P3 as INFO.\n'
} >> "$RESULTS_FILE"

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
EVENTS="$WORK/events.tsv"

"$PY" -I "$(winpath "$PROBE")" "${ARGS[@]}" > "$EVENTS"
py_rc=$?

# Safety net: whatever happened, leave the throwaway account unlocked (idempotent console command).
if vm_sudo clinic-manage unlock_account "$THROWAWAY" --reason "'security probe cleanup'" >/dev/null 2>&1; then
  result_info "cleanup: $THROWAWAY unlocked (console, audited)"
else
  result_info "cleanup: $THROWAWAY not unlocked (it may not exist if the lockout check did not run)"
fi

# Replay the probe's events into the results file (a file, not a pipe, so counters stay in this shell).
US=$'\x1f'
while IFS="$US" read -r kind a b; do
  CR="$(printf '\015')"; kind="${kind%"$CR"}"; a="${a%"$CR"}"; b="${b%"$CR"}"   # belt and braces: no CR from a Windows Python
  case "$kind" in
    H)     printf '\n### %s\n\n' "$a" >> "$RESULTS_FILE" ;;
    PASS)  result_pass "$a" ;;
    FAIL)  result_fail "$a" ;;
    INFO)  result_info "$a" ;;
    BLOCK) printf '%s' "$b" | base64 -d | result_block "$a" ;;
    RAW)   printf '\n' >> "$RESULTS_FILE"; printf '%s' "$a" | base64 -d >> "$RESULTS_FILE"; printf '\n' >> "$RESULTS_FILE" ;;
    *)     [ -n "$kind" ] && result_info "unrecognised probe output: $kind" ;;
  esac
done < "$EVENTS"

if [ "$py_rc" -ne 0 ]; then
  result_fail "probe.py exited with status $py_rc before finishing; the results above are partial"
fi

PROVED='- The application, running under its production settings behind nginx with self-signed TLS on a Hyper-V VM, was asked ordinary questions over real HTTPS: every route anonymously (GET, token-less POST, POST with a valid CSRF pair but no session), security headers and cookie flags on the sign-in page and on a signed-in page, CSRF behaviour of every route for a signed-in synthetic clerk, bounded sign-in lockout behaviour of one throwaway account, Host-header handling, DEBUG-off error pages, static serving, request-size limit, TLS version/cipher/certificate, session fixation, logout invalidation and the next= redirect.
- The "What the application lacks" table lists, with the setting or code that explains each, where the observed behaviour falls short of `docs/technical-plan/operations-and-costs.md` "Security and privacy design". FAIL lines are those gaps (P1/P2); they are findings, not script errors.
- The route list is the application'"'"'s own resolver output (clinic-manage shell), so a route added later is covered on the next run.'
NOT_PROVED='- This is not a penetration test and not a security review: no payload fuzzing, no injection or XSS testing, no authentication bypass attempts, no session-cookie forgery, no timing attack beyond a three-sample comparison, no business-logic abuse.
- No authenticated authorization matrix beyond the sampled personas (GET only, empty-body POSTs for CSRF); a persona'"'"'s write permissions were not exercised, so object-level access control is untested.
- TLS is a self-signed rig certificate: trust-chain, hostname and revocation behaviour of a real certificate, HSTS preload and browser behaviour are not shown. TLS findings describe the nginx configuration of the rig, not a provider edge.
- No WAF, CDN or provider firewall is in the path; the environment is LAN-only (Hyper-V Default Switch). Per-address rate limiting at nginx (limit_req) is not configured in this probe by design, so the result describes only what the application itself provides.
- It does not test uploads, scanning, log redaction, backups, SSH hardening, PostgreSQL exposure beyond a handful of TCP connects from the PC, secrets handling on the host, or re-authentication for payroll and grants.
- Synthetic data only; one run on one day against one build. Not client acceptance, not deployment approval.'

results_end "$PROVED" "$NOT_PROVED"
rc=$?
exit $(( rc > 0 ? 1 : 0 ))
