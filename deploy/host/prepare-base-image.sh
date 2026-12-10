#!/usr/bin/env bash
# Build the base VHDX for the staging VMs from the pinned Debian 12 generic cloud image.
# Needs: curl, sha512sum, Docker (a throwaway container converts the image; nothing is installed on
# the host). Not elevated. Idempotent: skips work already done.
#   deploy/host/prepare-base-image.sh
set -euo pipefail
. "$(dirname "$0")/../lib/common.sh"

IMAGE_DIR_URL="https://cloud.debian.org/images/cloud/bookworm/20261026-2643"
IMAGE_FILE="debian-12-generic-amd64-20261026-2643.qcow2"
IMAGE_SHA512="ba6073af9f789c0f7d6b73ec1b23bb207f07f06f2d31bfd3ce5e550fe43eb9415ef983dc0e039014cd59797e0cbea5c32592e6900fa8f974f2e4466b88ff0d80"
# Pinned by digest; recorded in deploy/versions.md.
CONVERTER_IMAGE="debian@sha256:99c0b25c46d0214d5a2091092e7908907dcaecd6a962cde0ac700acee222b6f3"

base="$RIG_HOME/base"; mkdir -p "$base"
qcow="$base/$IMAGE_FILE"
if [ -s "$base/debian12-base.vhdx" ]; then
  log "base disk already prepared: $(winpath "$base/debian12-base.vhdx") (delete it to rebuild)"
  exit 0
fi

if [ ! -s "$qcow" ]; then
  log "downloading $IMAGE_FILE (about 428 MB) from cloud.debian.org (the pinned Debian cloud image)"
  curl -fSL --retry 3 -o "$qcow.part" "$IMAGE_DIR_URL/$IMAGE_FILE"
  mv "$qcow.part" "$qcow"
fi
echo "$IMAGE_SHA512  $qcow" | sha512sum -c - >/dev/null || die "checksum mismatch for $IMAGE_FILE"
log "image checksum verified"

if [ ! -s "$base/debian12-base.vhdx" ]; then
  log "converting to a 20 GB dynamic VHDX in a throwaway container ($CONVERTER_IMAGE)"
  # docker create/cp instead of a bind mount: Docker Desktop's file share showed stale or empty views
  # of this folder on the S11 machine.
  cid="$(docker create "$CONVERTER_IMAGE" sh -ec "
    apt-get update -qq >/dev/null && apt-get install -y -qq qemu-utils >/dev/null
    qemu-img --version | head -1
    qemu-img resize -f qcow2 /in.qcow2 20G
    qemu-img convert -f qcow2 -O vhdx -o subformat=dynamic,block_state_zero=off,block_size=1M /in.qcow2 /out.vhdx
    qemu-img info /in.qcow2 | grep -i virtual; ls -l /out.vhdx")"
  trap 'docker rm -f "$cid" >/dev/null 2>&1 || true' EXIT
  MSYS_NO_PATHCONV=1 docker cp "$(winpath "$qcow")" "$cid:/in.qcow2"
  docker start -a "$cid"
  # Stream the file out through stdout and write it from bash: docker cp into this folder failed with
  # "too many levels of symbolic links". (Hyper-V refusing the file was NOT a format problem: see
  # New-StagingVm.ps1 on inherited ACL entries.)
  docker cp "$cid:/out.vhdx" - | tar -xO -f - > "$base/debian12-base.vhdx.part"
  mv -f "$base/debian12-base.vhdx.part" "$base/debian12-base.vhdx"
fi

ls -l "$base/debian12-base.vhdx"
log "base image ready: $(winpath "$base/debian12-base.vhdx")"
