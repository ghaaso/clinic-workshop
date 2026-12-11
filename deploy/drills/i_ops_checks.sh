#!/usr/bin/env bash
# Drill (i): host hardening and operations checks (S11): the production migrator cannot create databases,
# grant verification catches a re-granted TEMPORARY, the documents cleanup runs from its timer unit, the
# sign-in rate limit answers 429 after the burst, security headers and request ids reach the browser and the
# log, the logs hold no password, authenticator secret or salary figure, the heartbeat document and the
# off-host watcher notice failures, log rotation and journal caps hold, and the web unit's sandboxing score.
#   deploy/drills/i_ops_checks.sh
# Precondition: provisioned VM at a commit that contains S11, synthetic world seeded (including the pay layer),
# `rig.sh offsite` run at least once.
set -uo pipefail
. "$(dirname "$0")/../lib/common.sh"
RIG="$RIG_DEPLOY/host/rig.sh"
results_begin i_ops_checks "Drill (i): hardening and operations checks"
ip="$(vm_ip)"
logins="$RIG_HOME/secrets/$RIG_VM_NAME.logins.json"

# ---- F-S11-1: roles ---------------------------------------------------------------------------------
vm_ssh 'sudo clinic-audit' >"$RIG_HOME/i-audit.txt" 2>&1 && result_pass "clinic-audit: every host posture check passes" || result_fail "clinic-audit reports FAIL lines"
result_block "clinic-audit:" < "$RIG_HOME/i-audit.txt"
out="$(vm_ssh 'sudo bash -c "PGPASSWORD=\$(sed -n s/^CLINIC_DB_MIGRATOR_PASSWORD=//p /etc/clinic/migrate.env) psql -h 127.0.0.1 -U clinic_migrator -d postgres -Atc \"CREATE DATABASE s11_probe_db\" 2>&1"')"
echo "$out" | grep -qi "permission denied" && result_pass "the production migrator cannot create a database (F-S11-1): ${out:0:80}" || result_fail "the migrator could create a database or the probe failed: $out"
out="$(vm_ssh 'sudo bash -c "PGPASSWORD=\$(sed -n s/^CLINIC_DB_RUNTIME_PASSWORD=//p /etc/clinic/web.env) psql -h 127.0.0.1 -U clinic_runtime -d clinic -Atc \"CREATE TEMPORARY TABLE s11_probe (x int)\" 2>&1"')"
echo "$out" | grep -qi "permission denied" && result_pass "the runtime role cannot create a temporary table: ${out:0:80}" || result_fail "the runtime role created a temporary table: $out"

# ---- GT-09: the durability audit sees a per-role override, and a clean host passes again --------------------------------------
vm_ssh 'sudo -u postgres psql -qAt -c "ALTER ROLE clinic_runtime SET synchronous_commit = off"'
out="$(vm_ssh 'sudo clinic-audit 2>&1')"
echo "$out" | grep -E "durab|pg_db_role" | result_block "clinic-audit with 'ALTER ROLE clinic_runtime SET synchronous_commit = off':"
echo "$out" | grep -q "FAIL  durability setting overridden per database or role: clinic_runtime" && result_pass "the audit fails on a per-role durability override (clinic_runtime ... synchronous_commit=off)" || result_fail "the audit did not notice a per-role synchronous_commit override"
vm_ssh 'sudo -u postgres psql -qAt -c "ALTER ROLE clinic_runtime RESET synchronous_commit"'
grep -q "PASS  PostgreSQL is durable in the clinic database" "$RIG_HOME/i-audit.txt" && grep -q "PASS  no per-database or per-role override" "$RIG_HOME/i-audit.txt" && result_pass "the audit on the clean host reports durable settings and no override (lines in the audit block above)" || result_fail "the clean host's audit lacks the durability lines"

# ---- F-S11-2: verify_grants notices a re-granted TEMPORARY ---------------------------------------------
vm_ssh 'sudo -u postgres psql -qAt -c "GRANT TEMPORARY ON DATABASE clinic TO clinic_runtime"'
out="$(vm_ssh 'sudo clinic-manage verify_grants --production 2>&1')"; rc=$?
echo "$out" | grep -E "FAIL" | head -3 | result_block "verify_grants after 'GRANT TEMPORARY' (what a restore used to leave behind):"
echo "$out" | grep -q "FAIL.*TEMPORARY" && result_pass "verify_grants fails when the runtime role has TEMPORARY (the restored-database case)" || result_fail "verify_grants did not notice the grant"
vm_ssh 'sudo -u postgres psql -qAt -c "REVOKE TEMPORARY ON DATABASE clinic FROM PUBLIC, clinic_runtime"'
vm_ssh 'sudo clinic-manage verify_grants --production' >"$RIG_HOME/i-grants.txt" 2>&1 && result_pass "verify_grants --production passes again after the revoke" || result_fail "verify_grants --production fails on the clean host"
result_block "verify_grants --production (clean host):" < "$RIG_HOME/i-grants.txt"

# ---- F-S11-3 and S03: documents cleanup from its unit ------------------------------------------------------
vm_ssh 'sudo systemctl start clinic-cleanup.service' ; rc=$?
vm_ssh 'sudo journalctl -u clinic-cleanup.service -n 6 --no-pager -o cat' | result_block "clinic-cleanup.service (run by hand, as the timer would):"
[ "$(vm_ssh 'systemctl show -p Result --value clinic-cleanup.service')" = success ] && result_pass "clinic-cleanup.service finished with result=success" || result_fail "clinic-cleanup.service did not succeed"
vm_ssh 'systemctl list-timers "clinic-*" --no-pager' | result_block "Timers:"

# ---- F-S11-4: sign-in rate limit ---------------------------------------------------------------------------------
jar=$(mktemp); tok=$(curl -ks -c "$jar" "https://$ip/login/" | grep -o 'name="csrfmiddlewaretoken" value="[^"]*"' | head -1 | cut -d'"' -f4)
codes=""
for n in $(seq 1 40); do
  c=$(curl -ks -b "$jar" -c "$jar" -o /dev/null -w '%{http_code}' -e "https://$ip/login/" -d "csrfmiddlewaretoken=$tok&username=syn-nobody-$n&password=wrong-password-$n" "https://$ip/login/"); codes="$codes $c"
done
result_info "40 rapid sign-in POSTs from one address (unknown usernames, so no account is locked): $codes"
echo "$codes" | grep -q 429 && result_pass "the proxy answers 429 after the burst (nginx limit_req on sign-in POSTs)" || result_fail "no 429 in 40 rapid sign-in POSTs"
g=$(curl -ks -o /dev/null -w '%{http_code}' "https://$ip/login/"); [ "$g" = 200 ] && result_pass "a GET of the sign-in page is not limited while POSTs are (200)" || result_fail "GET /login/ -> $g while limited"
s=$(curl -ks -o /dev/null -w '%{http_code}' "https://$ip/static/clinic/app.css"); [ "$s" = 200 ] && result_pass "static files are not limited (200)" || result_fail "static -> $s"
vm_ssh 'sudo grep -c "limiting requests" /var/log/nginx/clinic-error.log' | info_from "nginx error log: 'limiting requests' lines"
sleep 62
c=$(curl -ks -b "$jar" -c "$jar" -o /dev/null -w '%{http_code}' -e "https://$ip/login/" -d "csrfmiddlewaretoken=$tok&username=syn-nobody-x&password=wrong-password-x" "https://$ip/login/"); rm -f "$jar"
[ "$c" != 429 ] && result_pass "after a minute the same address is answered by the application again (HTTP $c)" || result_fail "still limited after 62 s"
# the 40 unknown-name attempts also counted against this machine's address in the application's own throttle (20 failures pause an address
# for every source that is not a known device): clear it, or every later sign-in from this PC is refused
addr="$(vm_ssh "sudo grep ' POST /login/ ' /var/log/nginx/clinic-access.log | grep -v '^127[.]0[.]0[.]1 ' | tail -1 | cut -d' ' -f1")"
vm_ssh "sudo -n clinic-manage unlock_address $addr --reason 'drill i cleanup'" | info_from "cleanup of the application's address pause for $addr"
result_info "F-S01-1 (anyone who knows a username could lock that account) is closed by the identity follow-up (a per-source throttle, D01-23: the account itself is no longer locked by wrong passwords); this proxy limit is what caps many addresses, because every unthrottled attempt costs one scrypt check on a worker"

# ---- GT-26: an IPv6 client is limited by its /64, an IPv4 client by its address -------------------------------------------------
# The rig's site listens on IPv4 only, so the key map (the one the site uses: /etc/nginx/conf.d/clinic-log.conf) is exercised by a
# scratch nginx on [::]:8444 that includes that very file, with the zone's rate (30 a minute: one request per two seconds) and no burst (nginx's default). Addresses
# from documentation space are added to the loopback for the duration of the check: two in one /64 and one in another.
v6="$(vm_ssh 'sudo bash -s' <<'EOS' 2>&1
set -u
ip -6 addr add 2001:db8:5:1::2/128 dev lo nodad 2>/dev/null; ip -6 addr add 2001:db8:5:1::3/128 dev lo nodad 2>/dev/null; ip -6 addr add 2001:db8:5:2::2/128 dev lo nodad 2>/dev/null
cat > /tmp/s11-v6.conf <<'NGX'
pid /tmp/s11-v6.pid;
error_log /tmp/s11-v6.err;
events {}
http {
    access_log off;
    include /etc/nginx/conf.d/clinic-log.conf;
    server {
        listen [::]:8444 ipv6only=off;   # dual-stack, as a real site that serves both families would be
        # not `return` here: it runs in the rewrite phase, before limit_req (the preaccess phase), and nothing would be limited
        location / { limit_req zone=clinic_login; try_files /s11-none @ok; }
        location @ok { return 200 "ok\n"; }
    }
}
NGX
nginx -c /tmp/s11-v6.conf 2>&1 || { echo "scratch nginx did not start: $(cat /tmp/s11-v6.err | tail -2)"; }
sleep 1
post() { curl -g -6 -s -o /dev/null -w '%{http_code}' --max-time 5 --interface "$1" -X POST "http://[::1]:8444/" || true; }
post4() { curl -s -o /dev/null -w '%{http_code}' --max-time 5 --interface "$1" -X POST "http://127.0.0.1:8444/"; }
a1=$(post 2001:db8:5:1::2); a2=$(post 2001:db8:5:1::3); b1=$(post 2001:db8:5:2::2)
v1=$(post4 127.0.0.1); v2=$(post4 127.0.0.2); v1b=$(post4 127.0.0.1)
sleep 3
a3=$(post 2001:db8:5:1::3)
echo "RESULT first_in_/64_a=$a1 second_in_same_/64=$a2 other_/64=$b1 same_/64_after_3s=$a3 ipv4_first=$v1 ipv4_other_address=$v2 ipv4_same_address_again=$v1b"
kill "$(cat /tmp/s11-v6.pid 2>/dev/null)" 2>/dev/null
ip -6 addr del 2001:db8:5:1::2/128 dev lo 2>/dev/null; ip -6 addr del 2001:db8:5:1::3/128 dev lo 2>/dev/null; ip -6 addr del 2001:db8:5:2::2/128 dev lo 2>/dev/null
rm -f /tmp/s11-v6.conf /tmp/s11-v6.pid /tmp/s11-v6.err
EOS
)"
echo "$v6" | result_block "IPv6 key check (scratch nginx including clinic-log.conf, limit 1 request per 2 s, no burst):"
case "$v6" in
  *"first_in_/64_a=200 second_in_same_/64=429 other_/64=200 same_/64_after_3s=200 ipv4_first=200 ipv4_other_address=200 ipv4_same_address_again=429"*) result_pass "two addresses in one /64 share one bucket (200 then 429), another /64 has its own (200), the bucket refills (200); on the same dual-stack listener two IPv4 clients have their own buckets (200, 200) and one address is limited (429)" ;;
  *) result_fail "the IPv6 /64 key did not behave as designed: $(echo "$v6" | grep RESULT | tail -1)" ;;
esac

# ---- F-S01-2, F-S11-8: headers and request id ----------------------------------------------------------------------
hdr="$(curl -ksI "https://$ip/login/")"; rid="$(printf '%s' "$hdr" | tr -d '\r' | sed -n 's/^[Xx]-[Rr]equest-[Ii][Dd]: //p')"
printf '%s\n' "$hdr" | tr -d '\r' | grep -iE "^(content-security-policy|permissions-policy|x-frame-options|x-content-type|referrer-policy|cache-control|x-request-id|strict-transport|cross-origin)" | result_block "Response headers of GET /login/:"
printf '%s' "$hdr" | grep -qi "content-security-policy: default-src 'none'; script-src 'self'; style-src 'self'" && result_pass "Content-Security-Policy present with default-src 'none'" || result_fail "no Content-Security-Policy"
printf '%s' "$hdr" | grep -qi "frame-ancestors 'none'" && result_pass "frame-ancestors 'none' (frame restriction)" || result_fail "no frame-ancestors"
printf '%s' "$hdr" | grep -qi "^permissions-policy:" && result_pass "Permissions-Policy present" || result_fail "no Permissions-Policy"
nf="$(curl -ksI "https://$ip/no-such-page/")"; printf '%s' "$nf" | grep -qi "content-security-policy" && result_pass "the 404 page carries the policy too" || result_fail "404 without a policy"
rd="$(curl -ksI "https://$ip/stock/")"; printf '%s' "$rd" | grep -qi "content-security-policy" && result_pass "the redirect to sign-in carries the policy too" || result_fail "redirect without a policy"
[ -n "$rid" ] && result_pass "response carries X-Request-ID ($rid)" || result_fail "no X-Request-ID"
if vm_ssh "sudo grep -c '$rid' /var/log/nginx/clinic-access.log" | grep -qv '^0$'; then result_pass "the same id is in nginx's access log"; else result_fail "request id not in nginx's access log"; fi
if vm_ssh "sudo journalctl -u clinic-web.service --since '-5 min' --no-pager -o cat | grep -c 'request_id=$rid'" | grep -qv '^0$'; then result_pass "the same id is in the application's log line"; else result_fail "request id not in the application log"; fi
vm_ssh "sudo journalctl -u clinic-web.service --since '-5 min' --no-pager -o cat | grep 'request_id=$rid'" | result_block "The application's line for that request:"

# ---- F-S11-8: nothing secret in the logs ---------------------------------------------------------------------------------
# GT-02: the needles are every synthetic account's password and authenticator secret plus fixed strings. The drill FAILS when the
# logins file does not give one password per account (a seed run without --reissue-logins records none), and it proves the scan can
# find something: a canary is generated ON THE VM (so no command line of the PC ever holds it, and sudo's own journal entry cannot
# supply it), written to the journal, and found by the very function that then scans for the needles. The needle file is written
# with LF only: Python on Windows writes CRLF to a redirected stdout, and grep -F -f would then look for "secret<CR>" and match nothing.
uv run --project "$RIG_REPO_ROOT" python - "$logins" <<'PY' > "$RIG_HOME/i-needles.crlf" 2> "$RIG_HOME/i-needles.err"
import json, sys
sys.stdout.reconfigure(newline="\n")
data = json.load(open(sys.argv[1]))
accounts = data["accounts"] if isinstance(data["accounts"], list) else [dict(username=k, **v) for k, v in data["accounts"].items()]
needles, missing = [], []
for a in accounts:
    if not a.get("password"):
        missing.append(a["username"])
    for key in ("password", "totp_secret"):
        if a.get(key):
            needles.append(a[key])
if missing or not accounts:
    print(f"logins file has no password for {len(missing)} of {len(accounts)} accounts ({', '.join(missing[:5])}...): reseed with --reissue-logins", file=sys.stderr)
    sys.exit(1)
needles = sorted(set(n for n in needles if n))
print(f"accounts={len(accounts)} account_needles={len(needles)}", file=sys.stderr)
def ere(s):
    """A literal as an extended regular expression: every character that is not a letter or digit in its own bracket expression."""
    return "".join(c if c.isalnum() else ("[\\^]" if c == "^" else "[" + c + "]") for c in s)
# The pay figures are bounded by non-digits: an unbounded 7-digit string is found inside systemd's CPU counters
# (CPU_USAGE_NSEC=2027000000 matched "7000000" in the first run of this scan).
numeric = ["7654300", "76543.00", "7000000", "70000.00", "9999900", "99999.00"]
fixed = ["csrfmiddlewaretoken", "password=", "sessionid"]
for pattern in [ere(n) for n in needles] + [f"(^|[^0-9]){ere(n)}([^0-9]|$)" for n in numeric] + [ere(n) for n in fixed]:
    print(pattern)
PY
needles_rc=$?
tr -d '\r' < "$RIG_HOME/i-needles.crlf" | grep -v '^$' > "$RIG_HOME/i-needles.txt"
n_needles=$(wc -l < "$RIG_HOME/i-needles.txt" | tr -d ' ')
n_accounts=$(sed -n 's/^accounts=\([0-9]*\) .*/\1/p' "$RIG_HOME/i-needles.err")
if [ "$needles_rc" != 0 ] || [ -z "$n_accounts" ] || [ "$n_needles" -lt $((n_accounts + 9)) ]; then
  result_fail "the secret scan cannot be meaningful: needles built=$n_needles for ${n_accounts:-?} accounts (exit $needles_rc): $(tr '\n' ' ' < "$RIG_HOME/i-needles.err")"
else
  # a CR left in the file would make every pattern unmatchable
  cr="$(uv run --project "$RIG_REPO_ROOT" python -c 'import sys; print(open(sys.argv[1],"rb").read().count(b"\r"))' "$(winpath "$RIG_HOME/i-needles.txt")" | tr -d '\r')"
  if [ "$cr" = 0 ]; then
    result_pass "the needle file has $n_needles lines ending in LF only ($(cat "$RIG_HOME/i-needles.err")): one password per account, authenticator secrets, 9 fixed strings"
  else
    result_fail "the needle file still contains carriage returns: grep -F -f would match nothing"
  fi
  # use the credentials so that a logged password would exist to be found: sign in as the first clerk (no second factor)
  first="$(uv run --project "$RIG_REPO_ROOT" python -c "import json,sys; d=json.load(open(sys.argv[1])); p=[x for x in d['accounts'] if not x.get('totp_secret')][0]; print(p['username']+' '+p['password'])" "$logins")"
  set -- $first
  jar=$(mktemp); tok=$(curl -ks -c "$jar" "https://$ip/login/" | grep -o 'name="csrfmiddlewaretoken" value="[^"]*"' | head -1 | cut -d'"' -f4)
  code=$(curl -ks -b "$jar" -c "$jar" -o /dev/null -w '%{http_code}' -e "https://$ip/login/" -d "csrfmiddlewaretoken=$tok&username=$1&password=$2" "https://$ip/login/"); rm -f "$jar"
  [ "$code" = 302 ] && result_pass "the first synthetic clerk signs in with the password in the logins file (302), so that password is a live credential the scan is looking for" || result_fail "sign-in with the logins file's own first password -> $code: the file does not match the database"
  vm_scp_to "$RIG_HOME/i-needles.txt" /tmp/s11-needles.txt >/dev/null
  scan_out="$(vm_ssh 'sudo bash -s' <<'EOS'
set -u
needles=/tmp/s11-needles.txt
canary="s11canary$(head -c 32 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 24)"
logger -t clinic-canary "$canary"
sleep 2
printf '%s\n' "$canary" > /tmp/s11-canary.txt
# the journal in export format carries the command lines (sudo, systemd-run, ssh sessions) as well as the messages
logs() { journalctl --no-pager -o export; zcat -f /var/log/nginx/clinic-*.log* /var/log/postgresql/*.log* /var/log/clinic/*.log* 2>/dev/null; }
scan() { logs | grep -a -c -E -f "$1"; }
echo "CANARY=$(scan /tmp/s11-canary.txt)"
echo "MATCHES=$(scan "$needles")"
echo "SOURCES journal=$(journalctl --no-pager -o export | wc -l) nginx_access=$(zcat -f /var/log/nginx/clinic-access.log* 2>/dev/null | wc -l) nginx_error=$(zcat -f /var/log/nginx/clinic-error.log* 2>/dev/null | wc -l) postgres=$(zcat -f /var/log/postgresql/*.log* 2>/dev/null | wc -l) clinic=$(zcat -f /var/log/clinic/*.log* 2>/dev/null | wc -l)"
if [ "$(scan "$needles")" != 0 ]; then
  i=0
  while IFS= read -r needle; do
    i=$((i + 1)); printf '%s\n' "$needle" > /tmp/s11-one.txt
    echo "NEEDLE $i lines=$(scan /tmp/s11-one.txt)"
  done < "$needles"
fi
rm -f /tmp/s11-needles.txt /tmp/s11-canary.txt /tmp/s11-one.txt
EOS
)"
  printf '%s\n' "$scan_out" | result_block "Secret scan on the VM (counts only; the values are never printed):"
  canary_n="$(printf '%s\n' "$scan_out" | sed -n 's/^CANARY=//p')"; matches="$(printf '%s\n' "$scan_out" | sed -n 's/^MATCHES=//p')"
  [ "${canary_n:-0}" -ge 1 ] 2>/dev/null && result_pass "positive control: a canary generated on the VM and written to the journal is found by the same scan function ($canary_n line(s))" || result_fail "positive control failed: the scan did not find the canary (found '${canary_n:-}')"
  printf '%s\n' "$scan_out" | grep '^SOURCES' | grep -vE '(journal|nginx_access|postgres)=0( |$)' | grep -q . && result_pass "the journal, nginx's access log and PostgreSQL's log each contributed lines to the scan" || result_fail "a log the scan relies on was empty or unreadable: $(printf '%s\n' "$scan_out" | grep '^SOURCES')"
  [ "${matches:-x}" = 0 ] && result_pass "none of the $n_needles patterns (every synthetic password and authenticator secret, the pay figures, 'password=', 'csrfmiddlewaretoken', 'sessionid') appears in the journal (with command lines), the nginx logs, PostgreSQL's log or the application's own log files" || result_fail "${matches:-?} log lines match a secret pattern (the needle indexes are in the block above: all but the last 9 are accounts' secrets)"
fi

# ---- heartbeat and watcher ---------------------------------------------------------------------------------------------
vm_ssh 'sudo systemctl start clinic-health.service; sudo cat /var/lib/clinic-heartbeat/health.json' | result_block "Heartbeat document written by clinic-health:"
bash "$RIG" offsite >/dev/null 2>&1
bash "$RIG" watch >"$RIG_HOME/i-watch-ok.txt" 2>&1; rc=$?
result_block "Watcher against the healthy host (rig.sh watch):" < "$RIG_HOME/i-watch-ok.txt"
[ "$rc" = 0 ] && result_pass "the watcher reports OK on the healthy host (exit 0)" || result_fail "the watcher exited $rc on the healthy host"
bash "$RIG" watch --max-backup-age 1 >"$RIG_HOME/i-watch-stale.txt" 2>&1; rc=$?
[ "$rc" = 1 ] && grep -q "recovery set is" "$RIG_HOME/i-watch-stale.txt" && result_pass "a backup older than the limit raises an ALERT (limit lowered to 1 s to provoke it; exit 1)" || result_fail "backup-age alert not raised (exit $rc)"
sleep 6; bash "$RIG" watch --max-doc-age 2 >"$RIG_HOME/i-watch-stale2.txt" 2>&1; rc=$?
[ "$rc" = 1 ] && result_pass "a stale heartbeat document raises an ALERT (limit 1 s; exit 1)" || result_fail "stale-document alert not raised (exit $rc)"
tmp_state="$RIG_HOME/offsite/STATE.stale.json"; sed 's/"newest_set_utc":"[^"]*"/"newest_set_utc":"2026-01-01T00:00:00Z"/' "$RIG_HOME/offsite/STATE.json" > "$tmp_state"
token="$(vm_ssh 'sudo cat /etc/clinic/heartbeat.token')"
uv run --project "$RIG_REPO_ROOT" python "$RIG_DEPLOY/monitor/watch_heartbeat.py" "https://$ip/heartbeat/$token/health.json" --insecure --offsite-state "$tmp_state" >"$RIG_HOME/i-watch-offsite.txt" 2>&1; rc=$?; rm -f "$tmp_state"
[ "$rc" = 1 ] && grep -q "OFFSITE" "$RIG_HOME/i-watch-offsite.txt" && result_pass "an offsite copy older than 4 hours raises an ALERT (exit 1)" || result_fail "offsite-age alert not raised (exit $rc)"
vm_ssh 'sudo systemctl stop nginx'
bash "$RIG" watch >"$RIG_HOME/i-watch-down.txt" 2>&1; rc=$?
vm_ssh 'sudo systemctl start nginx'
[ "$rc" = 2 ] && result_pass "with the proxy stopped the watcher cannot fetch the document and alerts (exit 2)" || result_fail "unreachable host: exit $rc"
result_block "Watcher with nginx stopped:" < "$RIG_HOME/i-watch-down.txt"
wrong=$(curl -ks -o /dev/null -w '%{http_code}' "https://$ip/heartbeat/not-the-token/health.json"); [ "$wrong" != 200 ] && result_pass "the heartbeat path without the token is not served (HTTP $wrong)" || result_fail "heartbeat served without the token"
vm_ssh 'sudo grep -c heartbeat /var/log/nginx/clinic-access.log' | info_from "nginx access log lines mentioning the heartbeat path (token paths are not logged)"

# ---- rotation and caps ----------------------------------------------------------------------------------------------------
vm_ssh 'journalctl --disk-usage; cat /etc/systemd/journald.conf.d/clinic.conf; sudo logrotate -d /etc/logrotate.d/nginx 2>&1 | head -12' | result_block "Journal usage and caps; nginx logrotate dry run:"
vm_ssh 'sudo logrotate -f /etc/logrotate.d/nginx; ls -l /var/log/nginx | head -12' | result_block "After a forced nginx rotation:"
vm_ssh 'sudo ls /var/log/nginx | grep -c "clinic-access.log"' | grep -qv '^0$' && result_pass "nginx logs rotated and recreated" || result_fail "nginx access log missing after rotation"
code=$(curl -ks -o /dev/null -w '%{http_code}' "https://$ip/login/"); [ "$code" = 200 ] && result_pass "the site still serves after the forced rotation" || result_fail "GET /login/ -> $code after rotation"

# ---- sandboxing score -----------------------------------------------------------------------------------------------------
vm_ssh 'systemd-analyze security clinic-web.service --no-pager 2>/dev/null | tail -4' | result_block "systemd-analyze security clinic-web.service (summary line):"
vm_ssh 'sudo clinic-backup; sudo cat /var/lib/clinic/last-backup.json' | result_block "A backup run by hand: record written for the heartbeat:"

results_end "On the provisioned host: the host audit and the application's grant verification pass; the production migrator cannot create a database and the runtime role cannot create a temporary table; a re-granted TEMPORARY is detected and cleared; the documents cleanup runs from its service unit; the sign-in endpoint answers 429 to a rapid burst of POSTs from one address (and an IPv6 client is limited by its /64) while GETs and static files are unaffected; every response, redirects and error pages included, carries the Content-Security-Policy, the frame restriction and the Permissions-Policy and a request id that appears in nginx's log and the application's log line; no synthetic password, authenticator secret, pay figure, form field name or cookie name appears in any log; the heartbeat document is written and the off-host watcher reports OK on a healthy host and alerts on a stale document, an old backup, an old offsite copy and an unreachable host; nginx rotation works and the journal is capped." \
"That the limit is right for the clinic's network (shared address), that a real notification channel reaches a person, that the watcher works from a real second machine over the internet (it ran on the PC that hosts the VM), HSTS over a real certificate, a real 3-hourly timer run being waited for (the unit was started by hand), and the PC-off claim."
