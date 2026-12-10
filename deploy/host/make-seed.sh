#!/usr/bin/env bash
# Build the cloud-init NoCloud seed ISO for one VM (user "rig", the rig's SSH key, hostname,
# the packages needed before provisioning) and generate the rig's keys on first use.
#   deploy/host/make-seed.sh [vm-name]
# Not elevated. Uses the same throwaway Debian container as prepare-base-image.sh (genisoimage).
set -euo pipefail
. "$(dirname "$0")/../lib/common.sh"
name="${1:-$RIG_VM_NAME}"
CONVERTER_IMAGE="debian@sha256:99c0b25c46d0214d5a2091092e7908907dcaecd6a962cde0ac700acee222b6f3"

if [ ! -s "$RIG_KEY" ]; then
  ssh-keygen -q -t ed25519 -N "" -C "clinic-staging-rig" -f "$RIG_KEY"
  log "generated the rig SSH key $RIG_KEY (stays on this PC)"
fi
pub="$(cat "$RIG_KEY.pub")"

# Built outside the VM directory: Hyper-V changes that directory's ACLs and Docker Desktop's file share
# then shows a stale view of it.
work="$RIG_HOME/seed-build/$name"; rm -rf "$work"; mkdir -p "$work/seed" "$RIG_HOME/vms/$name"
cat > "$work/seed/meta-data" <<EOF
instance-id: $name-$(date -u +%Y%m%d%H%M%S)
local-hostname: $name
EOF
cat > "$work/seed/user-data" <<EOF
#cloud-config
hostname: $name
manage_etc_hosts: true
timezone: UTC
ssh_pwauth: false
disable_root: true
users:
  - name: $RIG_SSH_USER
    gecos: Staging rig operator
    groups: [sudo]
    sudo: "ALL=(ALL) NOPASSWD:ALL"
    shell: /bin/bash
    lock_passwd: true
    ssh_authorized_keys:
      - $pub
package_update: true
packages:
  - hyperv-daemons
  - git
  - curl
  - ca-certificates
  - gnupg
  - openssl
  - sysstat
  - rsync
runcmd:
  - [systemctl, enable, --now, hv-kvp-daemon.service]
  - [sh, -c, "echo ready > /var/lib/cloud/rig-seed-done"]
EOF

MSYS_NO_PATHCONV=1 docker run --rm -v "$(winpath "$work"):/work" "$CONVERTER_IMAGE" sh -ec '
  apt-get update -qq >/dev/null && apt-get install -y -qq genisoimage >/dev/null
  genisoimage -quiet -output /work/seed.iso -volid cidata -joliet -rock /work/seed/user-data /work/seed/meta-data'
# New-StagingVm.ps1 copies it into the VM directory after any old VM (which has the old ISO attached) is removed.
ls -l "$work/seed.iso"
