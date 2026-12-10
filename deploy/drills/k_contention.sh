#!/usr/bin/env bash
# Drill (k): contention and worker crashes (T13, T04, G04-18). Many concurrent clerks issue stock from the SAME
# item while receipts are verified and cash is posted, with more gunicorn workers than the proposed two (so
# transactions can really overlap), a recovery set taken every minute (backup during load), and gunicorn
# workers killed with SIGKILL while requests are in flight. Then: no invariant broken, no duplicate posting,
# and what the kernel's retry path and PostgreSQL's deadlock detector saw.
#   deploy/drills/k_contention.sh [minutes, default 5] [users, default 24] [workers, default 8]
# Precondition: provisioned VM with the LOAD world seeded (rig.sh seed ... load) and S04 on the commit.
set -uo pipefail
. "$(dirname "$0")/../lib/common.sh"
MINUTES="${1:-5}"; USERS="${2:-24}"; WORKERS="${3:-8}"
# K_KILL=0: no worker kills; K_ISSUE_ITEMS=0: clerks issue from any load item (the proposed-size run of T17: 2 workers,
# 12 clerks, a recovery set every 45 s during load, no kills); K_LABEL names the results file
KILL="${K_KILL:-1}"; ISSUE_ITEMS="${K_ISSUE_ITEMS:-1}"; LABEL="${K_LABEL:-contention}"
results_begin "k_${K_LABEL:-contention}" "Drill (k): contention with $USERS clerks on one item, $WORKERS workers, backups and worker kills during load"
vm_ssh 'sudo rm -f /tmp/k.stop' >/dev/null
# the disturbers run on the VM for the length of the load: a recovery set each minute, and a SIGKILL of one
# gunicorn worker (never the master) every 40 seconds
vm_ssh "sudo nohup bash -c 'end=\$((\$(date +%s) + $((MINUTES * 60 + 60)))); while [ \$(date +%s) -lt \$end ] && [ ! -e /tmp/k.stop ]; do systemctl start clinic-backup.service; sleep 45; done' >/tmp/k-backup.log 2>&1 &"
[ "$KILL" = 1 ] && vm_ssh "sudo nohup bash -c 'sleep 30; end=\$((\$(date +%s) + $((MINUTES * 60)))); while [ \$(date +%s) -lt \$end ] && [ ! -e /tmp/k.stop ]; do m=\$(systemctl show -p MainPID --value clinic-web.service); w=\$(pgrep -P \$m | shuf -n1); [ -n \"\$w\" ] && kill -9 \$w && echo \"\$(date -u +%T) killed worker \$w\" >> /tmp/k-kills.log; sleep 40; done' >/dev/null 2>&1 &"
vm_ssh 'sudo rm -f /tmp/k-kills.log'
before_docs=$(vm_ssh 'sudo -u postgres psql -d clinic -Atc "select count(*) from clinic_operations_posteddocument"')
E_LABEL="$LABEL" E_WORKERS="$WORKERS" RIG_ISSUE_ITEMS="$ISSUE_ITEMS" RIG_EVIDENCE="$RIG_EVIDENCE" bash "$RIG_DEPLOY/drills/e_load.sh" "$MINUTES" "$USERS" >"$RIG_HOME/k-e.log" 2>&1
e_rc=$?
vm_ssh 'sudo touch /tmp/k.stop'
cat "$RIG_HOME/k-e.log" | tail -3 | result_block "e_load (contention label) tail:"
e_file="$(ls -1t "$RIG_EVIDENCE"/e_load_${LABEL}-*.md | head -1)"
result_info "the load run's own results file: $(basename "$e_file") (exit $e_rc; its FAIL lines are listed below)"
grep -E "^- FAIL" "$e_file" | head -10 | result_block "FAIL lines of the load run:"
vm_ssh 'sudo cat /tmp/k-kills.log 2>/dev/null' | tee "$RIG_HOME/k-kills.txt" | result_block "gunicorn workers killed during the run:"
kills=$(wc -l < "$RIG_HOME/k-kills.txt" | tr -d ' ')
if [ "$KILL" = 1 ]; then [ "$kills" -gt 0 ] && result_pass "$kills worker(s) were SIGKILLed while requests were in flight" || result_fail "no worker was killed"; else result_info "worker kills were not requested for this run"; fi
vm_ssh 'sudo cat /var/lib/clinic/last-backup.json; sudo ls -1 /var/backups/clinic/sets | wc -l' | result_block "Recovery sets during the load (last record, number kept):"
vm_ssh 'sudo clinic-verify' >/dev/null 2>&1 && result_pass "ledger, projection and journal invariants hold after the run (a recovery set every 45 s; worker kills this run: $kills)" || result_fail "invariants broken after the run"
vm_ssh 'sudo -u postgres psql -d clinic -Atc "select count(*), count(distinct operation_key) from clinic_operations_posteddocument"' | info_from "posted documents and distinct operation keys now (one command may post several documents, so these differ; the source check below is the duplicate test)"
dups=$(vm_ssh 'sudo -u postgres psql -d clinic -Atc "select count(*) from (select source_kind, source_id, purpose from clinic_operations_posteddocument group by 1,2,3 having count(*) > 1) d"')
[ "$dups" = 0 ] && result_pass "no source was posted twice (one posting per source draft and purpose)" || result_fail "$dups source(s) posted more than once"
after_docs=$(vm_ssh 'sudo -u postgres psql -d clinic -Atc "select count(*) from clinic_operations_posteddocument"')
result_info "documents posted during the run: $((after_docs - before_docs))"
vm_ssh 'sudo -u postgres psql -d clinic -Atc "select deadlocks, xact_rollback from pg_stat_database where datname='"'"'clinic'"'"'"' | info_from "pg_stat_database deadlocks | rollbacks since the drill reset the counters"
vm_ssh 'sudo journalctl -u clinic-web.service --since "-'$((MINUTES + 3))' min" --no-pager -o cat | grep -ciE "RETRYABLE_BUSY|deadlock detected|could not serialize"' | info_from "application log lines with RETRYABLE_BUSY, deadlock or a serialization state"
vm_ssh 'sudo journalctl -u clinic-web.service --since "-'$((MINUTES + 3))' min" --no-pager -o cat | grep -E "Booting worker|Worker .* was sent SIGKILL|exited" | sed -E "s/^[^ ]+ //" | sort | uniq -c | sort -rn | head -6' | result_block "gunicorn's own lines about workers (journal):"
vm_ssh 'sudo grep -E "deadlock detected|still waiting|canceling statement" /var/log/postgresql/postgresql-17-main.log | tail -8 | cut -c1-220' | result_block "PostgreSQL log, newest deadlock and lock-wait lines (whole file):"
# the stock race itself, on the committed data: no negative balance, no orphan allocation
vm_ssh 'sudo -u postgres psql -d clinic -Atc "select count(*) from clinic_inventory_stockbalance where quantity < 0"' | info_from "negative stock balances (must be 0)"
vm_ssh "sudo bash -c 'echo GUNICORN_WORKERS=2 > /etc/clinic/gunicorn.env; systemctl restart clinic-web.service'" >/dev/null
result_info "gunicorn restored to the proposed 2 workers"

results_end "With $WORKERS gunicorn workers (above two, transactions can overlap that two could not), $USERS synthetic clerks issued stock from one single item, received and verified deliveries and posted cash for $MINUTES minutes while a recovery set was made every 45 seconds and one worker was SIGKILLed every 40 seconds. The ledger, projection and journal invariants were re-verified afterwards, duplicate postings and negative balances were searched for, and the application, gunicorn and PostgreSQL logs were read for the retry and deadlock paths. Whether the kernel's retry path was reached is stated in the lines above and is not assumed." \
"Contention beyond this host's two vCPUs, the plan's exact 2 postings per second for 15 minutes (the drill reports what 24 clerks produce), a crash of PostgreSQL itself or of the whole VM mid-transaction, and whether a deadlock that the detector resolves is visible to a user (the kernel retries it silently)."
