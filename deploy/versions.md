# Staging rig pins (4 November 2026)

Every version the rig fixes, where it is pinned, and how it was verified. Application pins (Django, psycopg, gunicorn, Python 3.13.18) come from `uv.lock` and `.python-version` and are not repeated here; see [the manifest](../docs/application/version-license-manifest.md).

| Component | Version | Pinned in | Licence | Verified by |
| --- | --- | --- | --- | --- |
| Debian cloud image | `debian-12-generic-amd64-20261026-2643.qcow2` (Debian 12.13 point release image of 26 October 2026) | `host/prepare-base-image.sh` (URL + SHA-512 `ba6073af…ff0d80`) | DFSG-free (Debian) | SHA-512 from `cloud.debian.org/images/cloud/bookworm/20261026-2643/SHA512SUMS`, compared on download |
| Converter container | `debian@sha256:99c0b25c46d0214d5a2091092e7908907dcaecd6a962cde0ac700acee222b6f3` (bookworm-slim) with Debian's `qemu-utils` 1:7.2+dfsg-7+deb12u18+b3 and `genisoimage` | `host/prepare-base-image.sh`, `host/make-seed.sh`, `host/rig.sh` (age keygen) | GPL-2.0 (qemu), GPL-2.0 (cdrkit) | digest from `docker image inspect` after pull |
| PostgreSQL | 17.x from `apt.postgresql.org` (bookworm-pgdg; 17.11-1.pgdg12+2 was current on 4 November 2026) | `vm/provision.sh` (`PG_MAJOR=17`; the exact package version is recorded by each provisioning in `/var/lib/clinic/provisioned.txt` and in every drill's results file) | PostgreSQL licence | `dpkg-query` on the VM |
| nginx | Debian 12's `nginx` (1.22.1) | `vm/provision.sh` | BSD-2-Clause | `dpkg-query` on the VM |
| uv | 0.13.7 (`uv-x86_64-unknown-linux-gnu.tar.gz`, SHA-256 `c5221ff4…6d83`) | `vm/provision.sh` | MIT or Apache-2.0 | SHA-256 from the GitHub release's `.sha256` file, compared on download |
| age | Debian 12's `age` (1.0.0) | `vm/provision.sh` | BSD-3-Clause | `dpkg-query` on the VM |
| Locust | 2.43.0 | `drills/d_resource_fit.sh`, `drills/e_load.sh` (`uv run --with locust==2.43.0`, on the PC only) | MIT | PyPI release page; the version used is printed into the drill results |
| cloud-init, hyperv-daemons, ufw, logrotate, sysstat, acl | Debian 12 packages at provisioning time | cloud-init seed and `vm/provision.sh` | Debian | `dpkg-query` on the VM |
| Hyper-V | the PC's Windows 11 Pro 10.0.26200 feature set (already enabled; nothing installed) | — | — | elevated probe, 4 November 2026 |

Installed on the PC by this session: nothing. Docker Desktop (already present) ran throwaway containers for image conversion and key generation; Locust runs in a temporary uv environment on each drill run. The Hyper-V feature was already enabled.

## Why not the plan's exact topology

- The plan names Caddy 2 as the TLS proxy; the rig uses nginx. Reason: a self-signed certificate and explicit `client_max_body_size`, access-log format without query strings and the `X-Forwarded-Proto` header are what the drills need, and nginx is in Debian's own repository. The settings' `SECURE_PROXY_SSL_HEADER` works with either. S11 decides; the drill scripts care only about the port and the headers.
- Hyper-V quick-create could not be scripted without administrator rights, so the three VM scripts run elevated through `Invoke-Elevated.ps1` (one UAC prompt each). Multipass was not installed.
- Hyper-V on this PC refused every VHD/VHDX produced by `qemu-img` while it sat under `%LOCALAPPDATA%` and accepted the same files under `C:\ClinicStagingRig`; the rig's state folder is there.
