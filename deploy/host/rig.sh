#!/usr/bin/env bash
# The staging rig's command line (Git Bash on the owner's PC). Every command is repeatable.
#   rig.sh prepare                       base disk + SSH key + recovery key pair (once)
#   rig.sh up [name]                     create a FRESH VM from the base disk (removes one of that name)
#   rig.sh provision [commit]            install the system and deploy <commit> (default: HEAD)
#   rig.sh deploy <commit>               deploy another commit to the running VM (upgrade path)
#   rig.sh rollback [previous|<sha12>] [--read-the-migrations]   code rollback, classified
#   rig.sh offsite [--keep N]           pull the recovery sets to this PC (the rehearsal offsite)
#   rig.sh watch                        run the off-host watcher against the VM's heartbeat document
#   rig.sh seed [layers] [size]          build the synthetic world, store the logins on this PC
#   rig.sh start [name]                  start the VM again (after a PC reboot; UAC prompt), then re-run provision + expose
#   rig.sh down [name]                   delete the VM and its disk
#   rig.sh ip | ssh [cmd...] | logins | status
#   rig.sh expose | unexpose             LAN access for the phone check (UAC prompt; removable)
# Environment: RIG_VM_NAME (default clinic-staging), RIG_HOME (default %LOCALAPPDATA%\ClinicStagingRig),
# WEB_WORKERS (default 2), RIG_CPU_CAP (percent of the vCPUs, default 100).
set -euo pipefail
. "$(dirname "$0")/../lib/common.sh"

DEFAULT_HOSTS_EXTRA="localhost"
RECOVERY_KEY="$RIG_HOME/secrets/recovery.key"       # the custodian's private key: PC only, never on the VM
RECOVERY_PUB="$RIG_HOME/secrets/recovery.pub"
AGE_IMAGE="debian@sha256:99c0b25c46d0214d5a2091092e7908907dcaecd6a962cde0ac700acee222b6f3"

pc_lan_ip() {
  "$PS_EXE" -NoProfile -Command "(Get-NetIPConfiguration | Where-Object { \$_.IPv4DefaultGateway -and \$_.NetAdapter.Status -eq 'Up' } | Select-Object -First 1).IPv4Address.IPAddress" | tr -d '\r'
}

cmd_prepare() {
  bash "$RIG_DEPLOY/host/prepare-base-image.sh"
  [ -s "$RIG_KEY" ] || ssh-keygen -q -t ed25519 -N "" -C "clinic-staging-rig" -f "$RIG_KEY"
  if [ ! -s "$RECOVERY_KEY" ]; then
    log "generating the recovery (age) key pair with a throwaway container"
    MSYS_NO_PATHCONV=1 docker run --rm -v "$(winpath "$RIG_HOME/secrets"):/out" "$AGE_IMAGE" sh -ec '
      apt-get update -qq >/dev/null && apt-get install -y -qq age >/dev/null
      age-keygen -o /out/recovery.key 2>/out/recovery.pub.txt
      sed -n "s/^Public key: //p" /out/recovery.pub.txt > /out/recovery.pub; rm /out/recovery.pub.txt'
  fi
  log "prepared: base disk, ssh key, recovery key pair (public: $(cat "$RECOVERY_PUB"))"
}

cmd_up() {
  [ -n "${1:-}" ] && RIG_VM_NAME="$1"
  export RIG_VM_NAME
  [ -s "$RIG_HOME/base/debian12-base.vhdx" ] || die "run: rig.sh prepare"
  log "removing any previous VM named $RIG_VM_NAME, then creating a fresh one (UAC prompt: Hyper-V needs administrator rights)"
  mkdir -p "$RIG_HOME/vms/$RIG_VM_NAME"
  bash "$RIG_DEPLOY/host/make-seed.sh" "$RIG_VM_NAME"
  local t0; t0=$(date +%s)
  ps_elevated "$RIG_DEPLOY/host/New-StagingVm.ps1" -Name "$RIG_VM_NAME" -RigHome "$(winpath "$RIG_HOME")" -CpuCapPercent "${RIG_CPU_CAP:-100}" -Replace
  wait_ssh 600 || die "ssh to $(vm_ip) did not come up"
  vm_ssh 'cloud-init status --wait >/dev/null 2>&1 || true; test -e /var/lib/cloud/rig-seed-done && echo cloud-init-done'
  log "VM $RIG_VM_NAME up at $(vm_ip) in $(( $(date +%s) - t0 )) s (create to ssh and cloud-init finished)"
}

ship_rig() { # copy deploy/ and the commit's roles script to the VM
  local sha="$1"
  vm_ssh 'sudo rm -rf /opt/clinic-rig/deploy; sudo install -d -m 0755 -o rig /opt/clinic-rig /opt/clinic-rig/deploy'
  tar -C "$RIG_DEPLOY" --exclude=drills --exclude=host -cf - . | vm_ssh 'tar -C /opt/clinic-rig/deploy -xf -'
  git -C "$RIG_REPO_ROOT" show "$sha:docker/postgres/init/10-clinic-roles.sh" | vm_ssh 'cat > /opt/clinic-rig/10-clinic-roles.sh'
  vm_ssh 'sudo chmod -R a+rX /opt/clinic-rig; sudo chmod +x /opt/clinic-rig/deploy/vm/*.sh /opt/clinic-rig/deploy/vm/files/clinic-* ; sudo sed -i "s/\r$//" /opt/clinic-rig/deploy/vm/*.sh /opt/clinic-rig/deploy/vm/files/* /opt/clinic-rig/10-clinic-roles.sh'
}

allowed_hosts() {
  local ip; ip="$(vm_ip)"
  local hosts="$ip,$RIG_VM_NAME,$RIG_VM_NAME.mshome.net,$DEFAULT_HOSTS_EXTRA"
  local lan; lan="$(pc_lan_ip || true)"
  # The phone reaches the VM through the PC's port proxy, so the PC's LAN address is a host name the
  # application sees in the Host header (Django drops the port before matching ALLOWED_HOSTS).
  [ -n "$lan" ] && hosts="$hosts,$lan"
  printf '%s' "$hosts"
}

cmd_provision() {
  local sha; sha="$(git -C "$RIG_REPO_ROOT" rev-parse "${1:-HEAD}^{commit}")"
  [ -s "$RECOVERY_PUB" ] || die "run: rig.sh prepare"
  ship_rig "$sha"
  vm_ssh "cat > /tmp/provision.env && sudo install -m 0600 /tmp/provision.env /opt/clinic-rig/provision.env && rm /tmp/provision.env" <<EOF
CLINIC_ALLOWED_HOSTS='$(allowed_hosts)'
CLINIC_TIME_ZONE='Asia/Karachi'
CLINIC_CURRENCY_CODE='PKR'
CLINIC_CURRENCY_EXPONENT='2'
WEB_WORKERS='${WEB_WORKERS:-2}'
BACKUP_RECIPIENT='$(cat "$RECOVERY_PUB")'
MANAGEMENT_SOURCE='172.16.0.0/12,192.168.0.0/16'   # both private blocks Hyper-V's NAT picks from: it changed from the first to the second at a PC reboot and locked ssh out
EOF
  local t0; t0=$(date +%s)
  vm_sudo bash /opt/clinic-rig/deploy/vm/provision.sh
  log "provision finished in $(( $(date +%s) - t0 )) s"
  cmd_deploy "$sha"
}

cmd_deploy() {
  local sha; sha="$(ship_commit "${1:?commit}")"
  ship_rig "$sha"
  vm_sudo bash /opt/clinic-rig/deploy/vm/deploy-release.sh "$sha"
}

cmd_rollback() { # code rollback to the previous release (classified; see operations-runbook.md)
  vm_ssh sudo -n bash /opt/clinic-rig/deploy/vm/rollback-release.sh "${@:-previous}"
}

cmd_offsite() { bash "$RIG_DEPLOY/host/offsite-pull.sh" "$@"; }

cmd_watch() { # the second-machine watcher, run here on the PC against the VM's heartbeat document
  local token ip; ip="$(vm_ip)"; token="$(vm_ssh 'sudo cat /etc/clinic/heartbeat.token')"
  uv run --project "$RIG_REPO_ROOT" python "$RIG_DEPLOY/monitor/watch_heartbeat.py" "https://$ip/heartbeat/$token/health.json" --insecure     --offsite-state "$RIG_HOME/offsite/STATE.json" "$@"
}

cmd_seed() {
  local layers="${1:-identity,catalogue,purchasing,stock,issues,finance}" size="${2:-small}"
  vm_ssh 'sudo install -d -m 0755 /opt/clinic-rig/deploy/world'
  tar -C "$RIG_DEPLOY" -cf - world | vm_ssh 'tar -C /opt/clinic-rig/deploy -xf -'
  vm_ssh 'sudo chmod -R a+rX /opt/clinic-rig; sudo install -d -o clinic -g clinic -m 0750 /var/lib/clinic/rig'
  vm_sudo clinic-python /opt/clinic-rig/deploy/world/seed_world.py --layers "$layers" --size "$size" "${@:3}" --logins-out /var/lib/clinic/rig/logins.json
  vm_ssh 'sudo cat /var/lib/clinic/rig/logins.json' > "$RIG_HOME/secrets/$RIG_VM_NAME.logins.json"
  log "logins stored at $RIG_HOME/secrets/$RIG_VM_NAME.logins.json (synthetic accounts; rig.sh logins prints them)"
}

cmd_down() {
  [ -n "${1:-}" ] && RIG_VM_NAME="$1"
  ps_elevated "$RIG_DEPLOY/host/Remove-StagingVm.ps1" -Name "$RIG_VM_NAME" -RigHome "$(winpath "$RIG_HOME")"
}

cmd_start() {
  [ -n "${1:-}" ] && RIG_VM_NAME="$1"
  ps_elevated "$RIG_DEPLOY/host/Start-StagingVm.ps1" -Name "$RIG_VM_NAME" -RigHome "$(winpath "$RIG_HOME")"
  wait_ssh 300 || die "ssh to $(vm_ip) did not come up"
  log "VM $RIG_VM_NAME is up at $(vm_ip). The address changes at every PC boot: run 'rig.sh provision HEAD' (refreshes allowed hosts, certificate, firewall) and 'rig.sh expose'"
}

cmd_logins() { cat "$RIG_HOME/secrets/$RIG_VM_NAME.logins.json"; }

cmd_expose() {
  local port="${RIG_LAN_PORT:-8443}"
  ps_elevated "$RIG_DEPLOY/host/Expose-OnLan.ps1" -VmAddress "$(vm_ip)" -ListenPort "$port"
  log "phone address: https://$(pc_lan_ip):$port/ (the application's allowed hosts must include it: rig.sh provision refreshes them)"
}
cmd_unexpose() { ps_elevated "$RIG_DEPLOY/host/Expose-OnLan.ps1" -VmAddress 0.0.0.0 -ListenPort "${RIG_LAN_PORT:-8443}" -Remove; }

cmd_status() {
  echo "VM: $RIG_VM_NAME  address: $(cat "$RIG_HOME/vms/$RIG_VM_NAME.ip" 2>/dev/null || echo none)"
  vm_ssh 'cat /var/lib/clinic/release.txt 2>/dev/null; systemctl is-active nginx clinic-web.service postgresql@17-main | paste -sd" "; free -m | sed -n 2p; ufw status | head -8' || true
}

case "${1:-}" in
  prepare) cmd_prepare ;;
  up) shift; cmd_up "${1:-}" ;;
  provision) shift; cmd_provision "${1:-HEAD}" ;;
  deploy) shift; cmd_deploy "$@" ;;
  rollback) shift; cmd_rollback "$@" ;;
  offsite) shift; cmd_offsite "$@" ;;
  watch) shift; cmd_watch "$@" ;;
  seed) shift; cmd_seed "$@" ;;
  start) shift; cmd_start "${1:-}" ;;
  down) shift; cmd_down "${1:-}" ;;
  ip) vm_ip ;;
  ssh) shift; vm_ssh "$@" ;;
  logins) cmd_logins ;;
  status) cmd_status ;;
  expose) cmd_expose ;;
  unexpose) cmd_unexpose ;;
  *) sed -n 2,19p "$0"; exit 2 ;;
esac
