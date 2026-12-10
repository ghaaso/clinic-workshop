#!/usr/bin/env bash
# Drill (l): T12 on the production-configured rig. Eleven synthetic people request every page and report that
# could show pay (HTML and JSON), and the answers are searched for the markers the seeder's `pay` layer planted
# (accrual, payment, funding, staff records, pay sheet, salary account). Only a person who holds the power may
# see a marker; the people who hold it are the positive controls (otherwise "nothing found" would mean nothing).
#   deploy/drills/l_restricted.sh
# Precondition: seeded world including the pay layer (rig.sh seed identity,catalogue,finance,pay).
set -uo pipefail
. "$(dirname "$0")/../lib/common.sh"
results_begin l_restricted "Drill (l): restricted pay figures and the salary account, as eleven different people"
rig_unlock_my_address   # an earlier drill may have left this PC's address paused by the sign-in throttle
ip="$(vm_ip)"; logins="$RIG_HOME/secrets/$RIG_VM_NAME.logins.json"
RS="$RIG_DEPLOY/drills/g_security/restricted.py"
PERSONAS="syn-owner syn-pay-maker syn-pay-approver syn-pay-payer syn-finance syn-cashier syn-doctor syn-maintainer syn-clerk-1 syn-reader syn-buyer"
out="$RIG_HOME/l-restricted.jsonl"; : > "$out"
for p in $PERSONAS; do
  MSYS_NO_PATHCONV=1 uv run --project "$(winpath "$RIG_REPO_ROOT")" python "$(winpath "$RS")" "https://$ip" "$(winpath "$logins")" "$p" >> "$out" 2>>"$RIG_HOME/l-err.txt"
done
uv run --project "$RIG_REPO_ROOT" python - "$(winpath "$out")" <<'PY' > "$RIG_HOME/l-verdict.txt"
import json, sys
rows = [json.loads(line) for line in open(sys.argv[1], encoding="utf-8") if line.strip()]
# payroll.read: accruals, staff, pay sheets. cash.full: the salary-paying account as a cash account (its funding,
# its cash-out total, its name); that a finance operator sees the salary account's cash figures is the seeder's
# own persona definition and S07 design; whether it should is an owner question (Q-03).
PAY_ONLY = {"accrual 76543.00", "staff record", "pay sheet"}
CASH_FULL = {"funding 99999.00", "payment 70000.00", "salary account"}
print("| Person | Capabilities that matter | Pages 200 / 403 | Markers seen (page: marker) | Verdict |")
print("| --- | --- | --- | --- | --- |")
bad = 0
for r in rows:
    if "error" in r:
        print(f"| {r['persona']} | | | sign-in failed | FAIL |"); bad += 1; continue
    caps = set(r.get("capabilities") or [])
    holds_pay, holds_cash = "payroll.read" in caps, "cash.full" in caps
    seen = {m for ms in r["markers_seen_on"].values() for m in ms}
    leaked = sorted(m for m in seen if (m in PAY_ONLY and not holds_pay) or (m in CASH_FULL and not (holds_pay or holds_cash)))
    verdict = "FAIL: sees " + ", ".join(leaked) if leaked else ("ok (holds the power and sees it)" if seen else "ok (sees none)")
    bad += bool(leaked)
    shown = "; ".join(f"{p}: {', '.join(ms)}" for p, ms in list(r["markers_seen_on"].items())[:4]) or "none"
    mine = ", ".join(sorted(c for c in caps if c.startswith("payroll") or c in ("cash.full", "report.finance", "data.export", "system.deploy", "audit.read"))) or "-"
    print(f"| {r['persona']} | {mine} | {r['ok_200']} / {r['refused_403']} | {shown} | {verdict} |")
print(f"\nSUMMARY leaks={bad}")
PY
cat "$RIG_HOME/l-verdict.txt" >> "$RESULTS_FILE"; printf '\n' >> "$RESULTS_FILE"
leaks="$(sed -n 's/^SUMMARY leaks=//p' "$RIG_HOME/l-verdict.txt")"
[ "$leaks" = 0 ] && result_pass "no person saw a restricted marker they do not hold the power for (HTML and JSON, 29 pages each)" || result_fail "$leaks person(s) saw restricted markers they should not (see the table)"
owner_seen=$(grep -c "syn-owner" "$out" | tr -d ' '); # a persona that could not sign in has no markers_seen_on key at all, so "not empty" is required, not "not the empty object"
grep '"persona": "syn-owner"' "$out" | grep -q 'markers_seen_on": {"' && result_pass "positive control: the owner does see the markers (so absence elsewhere is meaningful)" || result_fail "the positive control (syn-owner) saw no marker or could not sign in: the markers or pages are wrong, the drill proves nothing"
grep '"persona": "syn-pay-maker"' "$out" | grep -q 'markers_seen_on": {"' && result_pass "positive control: the pay maker sees pay markers" || result_fail "the pay maker saw no marker or could not sign in"
result_info "403 counts per person are in the table; a page a person is refused is not an information leak"
results_end "Eleven synthetic accounts with different capability sets, signed in over HTTPS to the production-configured host (MFA where the account has it), requested the same list of pay, money, report, overview, history, export, people and import pages and the JSON variants of five of them; every answer was searched for the figures, names and references the seeder planted for the pay layer. The people who hold payroll.read or cash.full saw them (the controls), nobody else did." \
"Only GET requests: nobody tried to post a payment or an accrual or to change a grant (the local test suite covers those with real database races). The markers are the ones planted: a restricted figure that was never planted could not be found. Only the list of pages written here was requested; a route not on it (the probe's route enumeration in drill g covers all 116 routes for refusal, not for content) was not searched. The salary account's closing figure and the withheld aggregates of S07 and S09 are covered only through the markers (the funding amount, the payment amount)."
