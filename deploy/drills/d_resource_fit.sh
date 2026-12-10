#!/usr/bin/env bash
# Drill (d): resource fit against the 2 GB / 2 vCPU budget (T17). Samples memory and CPU inside the VM
# at idle, then during the load drill (e) at each gunicorn worker count tried, and reports the largest
# worker count whose peak leaves headroom under the budget.
#   deploy/drills/d_resource_fit.sh [worker counts, default "2 3 4"] [load minutes, default 3]
# Precondition: provisioned VM with the LOAD world seeded (rig.sh seed ... load) and the logins file.
# The full 10-minute run is drill (e); this drill uses shorter runs per worker count, and (e) records
# its own samples at the chosen count.
set -uo pipefail
. "$(dirname "$0")/../lib/common.sh"
WORKERS="${1:-2 3 4}"; MINUTES="${2:-3}"
LOCUST_VERSION="2.43.0"
results_begin d_resource_fit "Drill (d): resource fit at 2 GB RAM / 2 vCPU"
ip=$(vm_ip)
vm_ssh 'free -m; nproc; grep -m1 "model name" /proc/cpuinfo; echo "--- /proc/swaps:"; cat /proc/swaps' | result_block "Host sizing inside the VM:"
vm_ssh 'free -m | awk "/Mem:/ {print \$2}"' | xargs -I{} sh -c '[ {} -le 2100 ] && echo ok || echo big' | grep -q ok && result_pass "VM memory is the 2 GB budget" || result_fail "VM has more than 2 GB"
vm_ssh 'nproc' | grep -qx 2 && result_pass "VM has 2 vCPU" || result_fail "VM vCPU count is not 2"
vm_ssh 'tail -n +2 /proc/swaps | grep -q . && echo swap || echo noswap' | grep -q noswap && result_pass "no swap: memory pressure shows as OOM, not as hidden paging" || result_info "swap is enabled"

sample() { # label, seconds -> csv on the PC
  local label="$1" secs="$2"
  vm_ssh "sudo rm -f /tmp/sampler.stop /tmp/sample-$label.csv; sudo nohup bash /opt/clinic-rig/deploy/vm/files/sampler.sh /tmp/sample-$label.csv /tmp/sampler.stop 2 >/dev/null 2>&1 &"
  sleep "$secs"
  vm_ssh "sudo touch /tmp/sampler.stop; sleep 3; cat /tmp/sample-$label.csv" > "$RIG_HOME/sample-$label.csv"
  cp "$RIG_HOME/sample-$label.csv" "$RIG_EVIDENCE/d_resource_fit-${RESULTS_STAMP}-$label.csv"
}
summarize() { # csv -> one line
  uv run --project "$RIG_REPO_ROOT" python - "$1" <<'PY'
import csv, sys, statistics as st
rows = list(csv.DictReader(open(sys.argv[1])))
if not rows: print("no samples"); sys.exit()
f = lambda k: [float(r[k]) for r in rows]
used = f("mem_used_mb"); avail = f("mem_available_mb"); cpu = f("cpu_busy_pct")[1:] or [0]
print(f"samples={len(rows)} mem_used max={max(used):.0f}MB mean={st.mean(used):.0f}MB; mem_available min={min(avail):.0f}MB; "
      f"cpu busy mean={st.mean(cpu):.0f}% p95={sorted(cpu)[int(len(cpu)*0.95)-1 if len(cpu)>1 else 0]:.0f}% max={max(cpu):.0f}%; "
      f"load1 max={max(f('load1')):.2f}; rss max: gunicorn={max(f('web_rss_mb')):.0f}MB postgres={max(f('postgres_rss_mb')):.0f}MB nginx={max(f('nginx_rss_mb')):.0f}MB; db conns max={max(f('db_connections')):.0f}")
PY
}

# ---- idle ---------------------------------------------------------------------------------------
vm_ssh 'sudo systemctl restart clinic-web.service; sleep 5'
sample idle 60
idle_line=$(summarize "$RIG_HOME/sample-idle.csv"); result_info "idle (60 s): $idle_line"
vm_ssh 'ps -eo rss,comm --sort=-rss | head -12' | result_block "Largest processes at idle (RSS KB):"
vm_ssh 'sudo -u postgres psql -Atc "show shared_buffers" -c "show max_connections" -c "show work_mem"' | paste -sd' ' | info_from "postgres settings"

# ---- under load per worker count ----------------------------------------------------------------
logins="$RIG_HOME/secrets/$RIG_VM_NAME.logins.json"
[ -s "$logins" ] || { result_fail "no logins file; seed the load world first"; results_end "-" "-"; exit 1; }
best=""
for w in $WORKERS; do
  vm_ssh "echo GUNICORN_WORKERS=$w | sudo tee /etc/clinic/gunicorn.env >/dev/null; sudo systemctl restart clinic-web.service; sleep 5"
  vm_ssh "systemctl show -p MainPID --value clinic-web.service | xargs -I{} pgrep -c -P {}" | info_from "workers=$w: gunicorn child processes running"
  (
    cd "$RIG_REPO_ROOT"
    RIG_LOGINS="$logins" uv run --with "locust==$LOCUST_VERSION" --python 3.13 locust -f deploy/drills/loadtest/locustfile.py --headless -u 12 -r 2 -t "${MINUTES}m" --host "https://$ip" --csv "$RIG_HOME/locust-w$w" --only-summary >"$RIG_HOME/locust-w$w.log" 2>&1
  ) &
  lpid=$!
  sample "w$w" $(( MINUTES * 60 + 10 ))
  wait $lpid; lrc=$?
  line=$(summarize "$RIG_HOME/sample-w$w.csv"); result_info "workers=$w load ($MINUTES min, 12 clerks): $line"
  agg=$(grep -E '^"?,"?Aggregated' "$RIG_HOME/locust-w${w}_stats.csv" | head -1)
  result_info "workers=$w locust aggregated row (name,requests,failures,median,avg,min,max,avg size,rps,fail/s,p50,p66,p75,p80,p90,p95,p98,p99,p99.9,p99.99,p100): $agg"
  oom=$(vm_ssh 'sudo journalctl -k --since "-15 min" --no-pager | grep -ci "out of memory\|oom-kill" || true')
  [ "${oom:-0}" = 0 ] && result_pass "workers=$w: no OOM kill in the kernel log" || result_fail "workers=$w: $oom OOM-kill lines in the kernel log"
  minavail=$(uv run --project "$RIG_REPO_ROOT" python -c "import csv,sys; print(min(float(r['mem_available_mb']) for r in csv.DictReader(open(sys.argv[1]))))" "$RIG_HOME/sample-w$w.csv")
  # Fit rule: at least 256 MB available at the worst sample (room for a backup or a report) and no OOM.
  if [ "${oom:-0}" = 0 ] && [ "${minavail%.*}" -ge 256 ] && [ "$lrc" = 0 ]; then best="$w"; result_pass "workers=$w has memory headroom: min available ${minavail%.*} MB >= 256 MB, locust exit 0"; else result_info "workers=$w does not meet the fit rule (min available ${minavail%.*} MB, locust exit $lrc)"; fi
done
[ -n "$best" ] && result_pass "largest worker count with memory headroom (>= 256 MB available, no OOM, locust exit 0) under this load: $best; this is a MEMORY verdict only: compare the per-count CPU, throughput (rps) and p95 above, CPU saturated first" || result_fail "no worker count met the fit rule"
# Leave the unit at the plan's proposed two workers (the largest count that fits is a ceiling, not a recommendation:
# at 2 vCPU the CPU, not memory, is what limits further workers; see the per-count CPU figures above).
vm_ssh "echo GUNICORN_WORKERS=2 | sudo tee /etc/clinic/gunicorn.env >/dev/null; sudo systemctl restart clinic-web.service"
result_info "gunicorn left at 2 workers (the plan's proposal); largest count that fit memory and the rule: ${best:-none}"

# ---- a backup during load (the plan's peak case) -----------------------------------------------
vm_ssh 'sudo systemctl start clinic-backup.service; sudo cat /var/lib/clinic/last-backup.json' | result_block "Backup after load:"
vm_ssh 'df -h / | tail -1; sudo du -sh /var/lib/postgresql /var/backups/clinic /var/lib/clinic/documents 2>/dev/null' | result_block "Disk after the drill:"

results_end "At the 2 GB / 2 vCPU size, memory and CPU were sampled every 2 s at idle and during ${MINUTES}-minute runs of 12 synthetic clerks at each gunicorn worker count tried; the largest worker count leaving at least 256 MB available at the worst sample with no OOM is recorded, with per-process RSS, database connections, CPU and Locust aggregate numbers as evidence, and a backup was taken after the load." \
"A hosted VM's real CPU share and disk (this is the owner's PC's hypervisor). The 10-minute sustained run (drill e). Reports (S09) do not exist yet, so the report peak in the plan is not measured. Backup concurrent with load was not timed separately. Memory growth over days."
