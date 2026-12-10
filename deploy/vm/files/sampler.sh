#!/bin/bash
# Resource sampler for the drills: one CSV line every N seconds until the stop file appears.
#   sampler.sh <out.csv> <stop-file> [interval-seconds]
# Columns: epoch, mem_available_mb, mem_used_mb, swap_used_mb, cpu_busy_pct, load1, web_rss_mb,
# postgres_rss_mb, nginx_rss_mb, db_connections
out="$1"; stop="$2"; every="${3:-2}"
echo "epoch,mem_available_mb,mem_used_mb,swap_used_mb,cpu_busy_pct,load1,web_rss_mb,postgres_rss_mb,nginx_rss_mb,db_connections" > "$out"
prev_idle=0; prev_total=0
rss() { ps -eo rss,args | awk -v pat="$1" '$0 ~ pat && !/awk/ {s+=$1} END {printf "%d", s/1024}'; }
while [ ! -e "$stop" ]; do
  read -r _ u n s i w q sq _ < /proc/stat
  idle=$((i + w)); total=$((u + n + s + i + w + q + sq))
  if [ "$prev_total" -gt 0 ]; then cpu=$(( 100 * ( (total - prev_total) - (idle - prev_idle) ) / (total - prev_total) )); else cpu=0; fi
  prev_idle=$idle; prev_total=$total
  avail=$(awk '/MemAvailable/ {printf "%d", $2/1024}' /proc/meminfo)
  used=$(free -m | awk '/Mem:/ {print $3}')
  swap=$(free -m | awk '/Swap:/ {print $3}')
  conns=$(runuser -u postgres -- psql -d clinic -Atc "select count(*) from pg_stat_activity where datname='clinic'" 2>/dev/null || echo 0)
  echo "$(date +%s),$avail,$used,$swap,$cpu,$(cut -d' ' -f1 /proc/loadavg),$(rss 'gunicorn'),$(rss 'postgres:|/postgresql/17/bin/postgres'),$(rss 'nginx:'),$conns" >> "$out"
  sleep "$every"
done
