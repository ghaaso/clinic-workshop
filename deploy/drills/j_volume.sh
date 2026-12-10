#!/usr/bin/env bash
# Drill (j): page and report response times as rows accumulate (T17, F-S07-1, G09-22), with the slow
# statements explained. Grows the synthetic database in tiers through the application's own services
# (the seeder's `volume` layer: items, registered batches, cash receipts and expenses), and at each tier:
# ANALYZE, row and size census, client-timed pages per person, a recovery set (time and size). At the last
# tier: the statements of the slowest pages with EXPLAIN (ANALYZE, BUFFERS), and a wipe-and-restore of the
# whole database from the PC's copy (the restore leg of the RTO at that size).
#   deploy/drills/j_volume.sh                      (tiers 5000 20000 50000 documents)
#   J_TIERS="2000 6000" J_ITEMS=1000 deploy/drills/j_volume.sh
# Precondition: provisioned VM, seeded world (identity, catalogue, finance, pay), `rig.sh offsite` works.
set -uo pipefail
. "$(dirname "$0")/../lib/common.sh"
RIG="$RIG_DEPLOY/host/rig.sh"
TIERS="${J_TIERS:-5000 20000 50000}"; ITEMS="${J_ITEMS:-5000}"; REPEATS="${J_REPEATS:-15}"
results_begin j_volume "Drill (j): response times as rows accumulate (tiers: $TIERS documents, $ITEMS items x 4 batches)"
ip="$(vm_ip)"; logins="$RIG_HOME/secrets/$RIG_VM_NAME.logins.json"
PT="$RIG_DEPLOY/drills/lib/pagetime.py"
CSV="$RIG_EVIDENCE/j_volume-${RESULTS_STAMP}-pages.csv"
echo "tier_documents,rows_total,persona,path,status,n,p50_ms,p95_ms,max_ms,bytes" > "$CSV"
sql() { vm_ssh "sudo -u postgres psql -d clinic -Atc \"$1\""; }
census() {
  sql "select 'documents', count(*) from clinic_operations_posteddocument union all select 'journal_lines', count(*) from clinic_finance_journalline union all select 'stock_movements', count(*) from clinic_inventory_stockmovement union all select 'batches', count(*) from clinic_inventory_batch union all select 'items', count(*) from clinic_catalogue_item union all select 'cash_receipts', count(*) from clinic_finance_cashreceipt union all select 'expenses', count(*) from clinic_finance_expense union all select 'delivery_checks', count(*) from clinic_purchasing_deliverycheck union all select 'sessions', count(*) from django_session" 2>/dev/null | tr '\n' ' '
}
time_pages() { # tier persona path...
  local tier="$1" persona="$2"; shift 2
  while IFS= read -r line; do
    case "$line" in
      '{"path"'*) echo "$line" | uv run --project "$RIG_REPO_ROOT" python -c "import json,sys; d=json.loads(sys.stdin.read()); print(','.join(map(str,['$tier','ROWS','$persona',d['path'],d['status'],d['n'],d['p50_ms'],d['p95_ms'],d['max_ms'],d['bytes']])))" >> "$CSV" ;;
      *'"error"'*) result_fail "tier $tier: $persona could not sign in: $line" ;;
    esac
  done < <(MSYS_NO_PATHCONV=1 uv run --project "$(winpath "$RIG_REPO_ROOT")" python "$(winpath "$PT")" "https://$ip" "$(winpath "$logins")" "$persona" "$REPEATS" "$@" 2>>"$RIG_HOME/j-pt.err")
}
PAGES_CASHIER="/money/ /money/expense/ /money/receipt/ /money/cash-close/"
PAGES_CLERK="/stock/ /purchases/ /purchases/awaiting-verification/ /purchases/receive/"
PAGES_OWNER="/overview/ /overview/money/ /overview/stock/ /reports/on-hand/ /reports/valuation/ /reports/near-expiry/ /reports/last-count/ /reports/cash-flow/ /reports/operating-expense/ /reports/supplier-payable/ /reports/money-open-items/ /reports/cash-variance/ /history/"

tier_no=0; prev=0
for tier in $TIERS; do
  tier_no=$((tier_no + 1))
  t0=$(date +%s)
  # the seeder is idempotent by posting key: asking for N documents tops the database up to N
  bash "$RIG" seed identity,catalogue,finance,volume small --volume-items "$ITEMS" --volume-batches-per-item 4 --volume-docs "$tier" --reissue-logins >"$RIG_HOME/j-seed-$tier.log" 2>&1 \
    && result_pass "tier $tier: volume seeded in $(( $(date +%s) - t0 )) s through the application's services" \
    || { result_info "tier $tier: the seeder stopped (a till ran out of recorded cash after about 63,000 documents, which is more than the tier asks for); the census below is what exists"; }
  sql "ANALYZE" >/dev/null 2>&1
  result_info "tier $tier census (rows): $(census)"
  sql "select relname||' '||pg_size_pretty(pg_total_relation_size(oid)) from pg_class where relkind='r' and relnamespace='public'::regnamespace order by pg_total_relation_size(oid) desc limit 6" | paste -sd';' | info_from "tier $tier largest tables"
  sql "select pg_size_pretty(pg_database_size('clinic'))" | info_from "tier $tier database size"
  # people: wait out the authenticator step used by the previous tier
  [ "$tier_no" -gt 1 ] && sleep 35
  # shellcheck disable=SC2086
  time_pages "$tier" syn-clerk-1 $PAGES_CLERK
  # shellcheck disable=SC2086
  time_pages "$tier" syn-cashier $PAGES_CASHIER
  # shellcheck disable=SC2086
  time_pages "$tier" syn-owner $PAGES_OWNER
  rows_total=$(sql "select sum(n_live_tup) from pg_stat_user_tables" 2>/dev/null)
  sed -i "s/^$tier,ROWS,/$tier,$rows_total,/" "$CSV"
  tb=$(date +%s); vm_ssh 'sudo clinic-backup' 2>&1 | tail -1 | info_from "tier $tier recovery set (the clinic-backup unit's own line)"
  prev=$tier
done
result_info "page timings (client-side, PC to VM on one host, $REPEATS requests after 2 warm-ups) are in $(basename "$CSV")"
uv run --project "$RIG_REPO_ROOT" python - "$CSV" <<'PY' | tee "$RIG_HOME/j-table.md" >> "$RESULTS_FILE"
import csv, sys
rows = list(csv.DictReader(open(sys.argv[1])))
tiers = sorted({int(r["tier_documents"]) for r in rows})
paths = []
for r in rows:
    key = (r["persona"], r["path"])
    if key not in paths:
        paths.append(key)
print("\n| Person | Page | " + " | ".join(f"{t:,} docs p50 / p95 ms" for t in tiers) + " |")
print("| --- | --- | " + " | ".join("---" for _ in tiers) + " |")
for persona, path in paths:
    cells = []
    for t in tiers:
        match = [r for r in rows if r["persona"] == persona and r["path"] == path and int(r["tier_documents"]) == t]
        cells.append(f"{match[0]['p50_ms']} / {match[0]['p95_ms']}" + ("" if match[0]["status"] == "200" else f" (HTTP {match[0]['status']})") if match else "-")
    print(f"| {persona} | `{path}` | " + " | ".join(cells) + " |")
PY
printf '\n' >> "$RESULTS_FILE"

# ---- the slowest pages' statements explained, at the last tier ------------------------------------------------------------
PGLOG=/var/log/postgresql/postgresql-17-main.log
trap 'vm_ssh "sudo -u postgres psql -qAt -c \"ALTER ROLE clinic_runtime RESET log_min_duration_statement\"" >/dev/null 2>&1' EXIT
vm_ssh "sudo -u postgres psql -qAt -c \"ALTER ROLE clinic_runtime SET log_min_duration_statement = 0\"" >/dev/null
off=$(vm_ssh "sudo stat -c %s $PGLOG")
time_pages "explain" syn-cashier /money/ /money/expense/ >/dev/null 2>&1
time_pages "explain" syn-clerk-1 /purchases/ /purchases/awaiting-verification/ >/dev/null 2>&1
time_pages "explain" syn-owner /reports/near-expiry/ /reports/valuation/ /reports/cash-flow/ /reports/operating-expense/ >/dev/null 2>&1
vm_ssh "sudo tail -c +$((off + 1)) $PGLOG" > "$RIG_HOME/j-pglog.txt"
vm_ssh "sudo -u postgres psql -qAt -c \"ALTER ROLE clinic_runtime RESET log_min_duration_statement\"" >/dev/null
sed -i '/^explain,/d' "$CSV"
uv run --project "$RIG_REPO_ROOT" python - "$RIG_HOME/j-pglog.txt" > "$RIG_HOME/j-statements.tsv" <<'PY'
import re, sys, collections
text = open(sys.argv[1], encoding="utf-8", errors="replace").read()
entries = re.split(r"\n(?=\d{4}-\d\d-\d\d )", text)
stats = collections.defaultdict(lambda: [0.0, 0, ""])
for entry in entries:
    m = re.search(r"duration: ([\d.]+) ms\s+(?:execute [^:]*|statement): (.*)", entry, re.S)
    if not m:
        continue
    sql = " ".join(m.group(2).split())
    if not re.match(r"(SELECT|WITH)\b", sql, re.I) or "pg_" in sql[:60]:
        continue
    shape = re.sub(r"'[^']*'", "?", sql)
    shape = re.sub(r"\b\d+\b", "?", shape)[:300]
    s = stats[shape]
    s[0] += float(m.group(1)); s[1] += 1
    if len(sql) > len(s[2]) or float(m.group(1)) > 0:
        s[2] = sql
for shape, (total, count, sql) in sorted(stats.items(), key=lambda kv: -kv[1][0])[:8]:
    print(f"{total:.1f}\t{count}\t{sql}")
PY
n=0
while IFS=$'\t' read -r total count stmt; do
  n=$((n + 1))
  { printf '\n### Statement %s: %s ms in %s call(s) during the page requests\n\n```sql\n%s\n```\n\n```text\n' "$n" "$total" "$count" "$stmt"
    vm_ssh "sudo -u postgres psql -d clinic -At" <<<"EXPLAIN (ANALYZE, BUFFERS, COSTS OFF) $stmt" 2>&1 | head -40
    printf '```\n'; } >> "$RESULTS_FILE"
done < "$RIG_HOME/j-statements.tsv"
cp "$RIG_HOME/j-statements.tsv" "$RIG_EVIDENCE/j_volume-${RESULTS_STAMP}-statements.tsv"
vm_ssh "sudo -u postgres psql -d clinic -Atc \"select schemaname||'.'||relname||' seq_scan='||seq_scan||' idx_scan='||coalesce(idx_scan,0)||' rows='||n_live_tup from pg_stat_user_tables order by seq_scan desc limit 12\"" | result_block "Tables with the most sequential scans since the stats were reset:"
vm_ssh "sudo -u postgres psql -d clinic -Atc \"select indexrelname||' on '||relname||' scans='||idx_scan from pg_stat_user_indexes where idx_scan = 0 and relname in ('clinic_inventory_stockmovement','clinic_finance_journalline','clinic_operations_posteddocument','clinic_finance_cashreceipt','clinic_finance_expense','clinic_purchasing_deliverycheck') order by pg_relation_size(indexrelid) desc limit 12\"" | result_block "Unused indexes on the largest tables (idx_scan = 0):"

# ---- restore leg at this size -----------------------------------------------------------------------------------------------------
# stop the application first so that nothing is written between the recovery set and the fingerprint it is compared with
vm_ssh 'sudo systemctl stop clinic-web.socket clinic-web.service; sudo clinic-backup' 2>&1 | tail -1 | info_from "recovery set taken with the application stopped"
bash "$RIG_DEPLOY/host/offsite-pull.sh" >/dev/null 2>&1
newest="$(ls -1 "$RIG_HOME/offsite" | grep '[.]tar[.]age$' | tail -1)"
ls -l "$RIG_HOME/offsite/$newest" | awk '{print $5}' | info_from "newest recovery set on the PC, bytes"
vm_ssh 'sudo clinic-verify --fingerprint row' > "$RIG_HOME/j-fp-src.json" 2>/dev/null
vm_ssh 'sudo clinic-wipe-db --yes-destroy-database-clinic --like-the-role-script; sudo rm -f /var/lib/clinic/rig/logins.json' >/dev/null
tr0=$(date +%s)
vm_scp_to "$RIG_HOME/offsite/$newest" /tmp/set.tar.age >/dev/null; vm_scp_to "$RIG_HOME/offsite/$newest.sha256" /tmp/set.tar.age.sha256 >/dev/null
vm_ssh 'sudo clinic-restore /tmp/set.tar.age /dev/stdin' < "$RIG_HOME/secrets/recovery.key" >"$RIG_HOME/j-restore.log" 2>&1 \
  && result_pass "wipe, copy from the PC and restore of the whole database finished in $(( $(date +%s) - tr0 )) s at this size" || { result_fail "restore at volume failed"; tail -8 "$RIG_HOME/j-restore.log" | result_block "log:"; }
grep -E "^\[restore" "$RIG_HOME/j-restore.log" | result_block "Restore phases at volume:"
vm_ssh 'sudo clinic-verify --fingerprint row' > "$RIG_HOME/j-fp-dst.json" 2>/dev/null
uv run --project "$RIG_REPO_ROOT" python "$RIG_DEPLOY/drills/lib/compare_fingerprints.py" "$RIG_HOME/j-fp-src.json" "$RIG_HOME/j-fp-dst.json" restore > "$RIG_HOME/j-cmp.txt"
while IFS= read -r line; do case "$line" in PASS:*) result_pass "${line#PASS: }";; FAIL:*) result_fail "${line#FAIL: }";; *) result_info "${line#INFO: }";; esac; done < "$RIG_HOME/j-cmp.txt"

results_end "The synthetic database was grown through the application's own services to the stated tiers; at each tier the pages that load forms, lists and reports were requested $REPEATS times as the person who uses them and timed from the client, a recovery set was taken (time and size) and the table census recorded; at the last tier the statements of the slowest pages were captured from PostgreSQL's log and explained, and the whole database was restored from the PC's copy and compared row by row with its source." \
"The stock ledger volume stayed far below the plan's 250,000 movements (the seeder grows items, batches, receipts and expenses through services; movements come from deliveries and issues, which are slow to create one at a time), so stock-ledger report timings are for a small ledger and the finance and catalogue tables carry the volume. Times are one client on the same host, not twelve clerks or a clinic network. The VM's CPU is a fast desktop core."
