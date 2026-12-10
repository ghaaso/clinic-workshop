#!/usr/bin/env bash
# Drill (e): load and contention. Twelve synthetic clerks receive deliveries, post expenses, record
# receipts and close tills concurrently against the VM for ten minutes (Locust, run on the PC), with
# the VM sampled every 2 s. Reports error rates, p95 per operation, BUSY retries and the PostgreSQL
# log's deadlock and lock-wait lines.
#   deploy/drills/e_load.sh [minutes, default 10] [users, default 12]
# Precondition: provisioned VM with the LOAD world seeded; locust pinned below (MIT licence).
set -uo pipefail
. "$(dirname "$0")/../lib/common.sh"
MINUTES="${1:-10}"; USERS="${2:-12}"
# E_LABEL names the results file (e_load_<label>); RIG_SHARED_TILL=<till name> switches the clerks to one shared till.
LABEL="${E_LABEL:-baseline}"; WORKERS="${E_WORKERS:-}"
LOCUST_VERSION="2.43.0"
[ -n "$WORKERS" ] && vm_ssh "echo GUNICORN_WORKERS=$WORKERS | sudo tee /etc/clinic/gunicorn.env >/dev/null; sudo systemctl restart clinic-web.service; sleep 5"
results_begin "e_load_$LABEL" "Drill (e, $LABEL): ${MINUTES}-minute load with $USERS synthetic clerks${RIG_SHARED_TILL:+ on ONE shared till (${RIG_SHARED_TILL})}"
ip=$(vm_ip)
logins="$RIG_HOME/secrets/$RIG_VM_NAME.logins.json"
[ -s "$logins" ] || { result_fail "no logins file; run rig.sh seed ... load first"; results_end "-" "-"; exit 1; }
result_info "tool: locust $LOCUST_VERSION (MIT licence; https://github.com/locustio/locust), run on the PC with uv run --with, not installed on the VM"
result_info "workers: $(vm_ssh 'cat /etc/clinic/gunicorn.env')"
vm_ssh 'sudo journalctl --rotate >/dev/null 2>&1; sudo -u postgres psql -d clinic -Atc "select pg_stat_reset()" >/dev/null; sudo truncate -s0 /var/log/nginx/clinic-access.log' 2>/dev/null
PGLOG=/var/log/postgresql/postgresql-17-main.log
PGOFF=$(vm_ssh "sudo stat -c %s $PGLOG" 2>/dev/null || echo 0)   # only lines written after this offset belong to this run
pglog() { vm_ssh "sudo tail -c +$((PGOFF + 1)) $PGLOG"; }
vm_ssh "sudo rm -f /tmp/sampler.stop /tmp/sample-load.csv; sudo nohup bash /opt/clinic-rig/deploy/vm/files/sampler.sh /tmp/sample-load.csv /tmp/sampler.stop 2 >/dev/null 2>&1 &"
before_rows=$(vm_ssh 'sudo clinic-verify 2>/dev/null' | uv run --project "$RIG_REPO_ROOT" python -c "import json,sys; d=json.load(sys.stdin); print(sum(t['rows'] for t in d['tables'].values()))")
t0=$(date +%s)
(
  cd "$RIG_REPO_ROOT"
  RIG_LOGINS="$logins" RIG_SHARED_TILL="${RIG_SHARED_TILL:-}" RIG_ISSUE_ITEMS="${RIG_ISSUE_ITEMS:-0}" uv run --with "locust==$LOCUST_VERSION" --python 3.13 locust -f deploy/drills/loadtest/locustfile.py --headless -u "$USERS" -r 2 -t "${MINUTES}m" --host "https://$ip" --csv "$RIG_HOME/locust-load" --only-summary >"$RIG_HOME/locust-load.log" 2>&1
); lrc=$?
elapsed=$(( $(date +%s) - t0 ))
vm_ssh "sudo touch /tmp/sampler.stop; sleep 3; cat /tmp/sample-load.csv" > "$RIG_HOME/sample-load.csv"
cp "$RIG_HOME/sample-load.csv" "$RIG_EVIDENCE/e_load_${LABEL}-${RESULTS_STAMP}-samples.csv"
cp "$RIG_HOME/locust-load_stats.csv" "$RIG_EVIDENCE/e_load_${LABEL}-${RESULTS_STAMP}-locust-stats.csv"
cp "$RIG_HOME/locust-load_failures.csv" "$RIG_EVIDENCE/e_load_${LABEL}-${RESULTS_STAMP}-locust-failures.csv" 2>/dev/null
[ "$lrc" = 0 ] && result_pass "locust finished with exit 0 after $elapsed s" || result_fail "locust exit status $lrc after $elapsed s (failures recorded)"
tail -40 "$RIG_HOME/locust-load.log" | result_block "Locust summary (tail):"

uv run --project "$RIG_REPO_ROOT" python - "$RIG_HOME/locust-load_stats.csv" <<'PY' > "$RIG_HOME/load-table.md"
import csv, sys
rows = list(csv.DictReader(open(sys.argv[1])))
print("| Operation | Requests | Failures | p50 ms | p95 ms | p99 ms | Max ms |")
print("| --- | --- | --- | --- | --- | --- | --- |")
for r in rows:
    name = r["Name"] if r["Type"] else r["Name"]
    print(f"| {r['Type']} {name} | {r['Request Count']} | {r['Failure Count']} | {r['50%']} | {r['95%']} | {r['99%']} | {r['Max Response Time']} |")
PY
cat "$RIG_HOME/load-table.md" >> "$RESULTS_FILE"; printf '\n' >> "$RESULTS_FILE"
agg=$(grep -E '^"?,"?Aggregated' "$RIG_HOME/locust-load_stats.csv" | head -1)
total=$(echo "$agg" | cut -d, -f3); fails=$(echo "$agg" | cut -d, -f4); p95=$(echo "$agg" | cut -d, -f17)
result_info "aggregate: $total requests, $fails failures ($(uv run python -c "print(f'{100*$fails/max($total,1):.2f}')")%), p95 $p95 ms"
busy=$(grep -c 'BUSY-retry' "$RIG_HOME/locust-load_stats.csv" || true); conflict=$(grep -c 'CONFLICT-409' "$RIG_HOME/locust-load_stats.csv" || true)
busy_n=$(grep 'BUSY-retry' "$RIG_HOME/locust-load_stats.csv" | awk -F, '{s+=$3} END {print s+0}'); conflict_n=$(grep 'CONFLICT-409' "$RIG_HOME/locust-load_stats.csv" | awk -F, '{s+=$3} END {print s+0}')
result_info "RETRYABLE_BUSY retries seen by clients: $busy_n (across $busy operations); unexpected 409 conflicts: $conflict_n"
grep -E 'TASK ' "$RIG_HOME/locust-load_stats.csv" | awk -F, '{printf "%s: %s done, %s failed, p95 %s ms\n", $2, $3, $4, $17}' | result_block "Per task (whole operation, including form fetches):"

# ---- the VM's view -------------------------------------------------------------------------------
uv run --project "$RIG_REPO_ROOT" python - "$RIG_HOME/sample-load.csv" <<'PY' | xargs -0 -I{} bash -c 'echo "{}"' | while read -r l; do result_info "VM during load: $l"; done
import csv, sys, statistics as st
rows = list(csv.DictReader(open(sys.argv[1])))
f = lambda k: [float(r[k]) for r in rows]
cpu = f("cpu_busy_pct")[1:]
print(f"samples={len(rows)}; mem_used max={max(f('mem_used_mb')):.0f}MB; mem_available min={min(f('mem_available_mb')):.0f}MB; cpu mean={st.mean(cpu):.0f}% p95={sorted(cpu)[int(len(cpu)*0.95)-1]:.0f}%; load1 max={max(f('load1')):.2f}; gunicorn rss max={max(f('web_rss_mb')):.0f}MB; postgres rss max={max(f('postgres_rss_mb')):.0f}MB; db conns max={max(f('db_connections')):.0f}")
PY
pglog | grep -ciE "deadlock detected" | info_from "PostgreSQL log (this run only): deadlock detected lines"
pglog | grep -ciE "still waiting for|lock_timeout|canceling statement|could not serialize" | info_from "PostgreSQL log (this run only): lock-wait, cancel and serialization lines (log_lock_waits logs a wait only after deadlock_timeout, 1 s)"
pglog | grep -E "deadlock detected|still waiting|duration:" | sed -E "s/^[^ ]+ [^ ]+ //" | cut -c1-200 | sort | uniq -c | sort -rn | head -12 | result_block "PostgreSQL log (this run only), most frequent slow (>500 ms), lock-wait and deadlock lines:"
vm_ssh 'sudo journalctl -u clinic-web.service --since "-'$((MINUTES + 2))' min" --no-pager -o cat | grep -iE "RETRYABLE_BUSY|deadlock|serializ|Traceback|Error|worker timeout|Booting worker" | cut -c1-200 | sort | uniq -c | sort -rn | head -12' | result_block "Application log (journal), busy/deadlock/error lines:"
vm_ssh "sudo awk '{print \$6}' /var/log/nginx/clinic-access.log | sort | uniq -c | sort -rn" | result_block "nginx status code counts during the run:"
vm_ssh "sudo awk '\$6>=500' /var/log/nginx/clinic-access.log | wc -l" | xargs -I{} sh -c '[ {} -eq 0 ] && echo pass || echo fail' | grep -q pass && result_pass "no 5xx responses in the nginx log" || result_fail "5xx responses in the nginx log"
vm_ssh 'sudo clinic-verify' > "$RIG_HOME/fp-after-load.json" 2>/dev/null && result_pass "invariants hold after the load (verify_projections, journal balance)" || result_fail "invariants broken after load"
after_rows=$(uv run --project "$RIG_REPO_ROOT" python -c "import json,sys; d=json.load(open(sys.argv[1])); print(sum(t['rows'] for t in d['tables'].values()))" "$RIG_HOME/fp-after-load.json")
result_info "rows before $before_rows, after $after_rows (+$((after_rows - before_rows)))"
vm_ssh 'sudo -u postgres psql -d clinic -Atc "select xact_commit, xact_rollback, deadlocks, temp_files, blks_hit, blks_read from pg_stat_database where datname='"'"'clinic'"'"'"' | info_from "pg_stat_database (commits|rollbacks|deadlocks|temp files|blocks hit|blocks read) since reset"
oom=$(vm_ssh 'sudo journalctl -k --since "-'$((MINUTES + 2))' min" --no-pager | grep -ci "out of memory\|oom-kill" || true'); [ "${oom:-0}" = 0 ] && result_pass "no OOM kill during the run" || result_fail "$oom OOM-kill lines during the run"
p95_ok=$(uv run python -c "print('ok' if float('${p95:-99999}') < 1000 else 'no')"); [ "$p95_ok" = ok ] && result_pass "aggregate p95 under the plan's 1 s posting target (${p95} ms; note the aggregate mixes GETs and POSTs)" || result_info "aggregate p95 ${p95} ms is above the plan's 1 s posting target; see the per-operation table"

results_end "For $MINUTES minutes, $USERS concurrent synthetic clerks posted real transactions through the real screens over HTTPS against the production-configured VM; per-operation request counts, failure counts and latency percentiles are in the table, BUSY retries and 409s are counted separately, the PostgreSQL log was read for deadlocks and lock waits, the application log for RETRYABLE_BUSY and tracebacks, memory/CPU were sampled, and the ledger invariants were re-verified afterwards." \
"The load is Locust's own mix, not measured clinic behaviour (the plan's 2 postings/second for 15 minutes with 10 sessions is a planning scenario; this run's rate is whatever $USERS clerks with 1-3 s think time produce). Issuing (S04) is in the mix when the commit has the screen. Latency over the clinic's real network and devices is not measured (the PC and the VM share one host). Reports are requested only through the clerks' browse task; the report pages are timed one by one by drill j."
