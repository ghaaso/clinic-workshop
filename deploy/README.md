# Staging rig (deploy/)

Status: PROPOSED rehearsal tooling for slice S11, written 4 November 2026 (extended by the S11 session on 5 November: [S11 task record](../docs/tasks/s11-operations/task.md), [operations runbook](../docs/application/operations-runbook.md)) in the staging-rig session on the owner's PC. Everything here is synthetic and local: no provider account, no purchase, no deployment to a real host, no real clinic data. Task record: [docs/tasks/staging-rig/task.md](../docs/tasks/staging-rig/task.md). Owner's phone check: [docs/application/staging-rig.md](../docs/application/staging-rig.md). Pins: [versions.md](versions.md).

## What it is

A Debian 12 virtual machine under the PC's Hyper-V, sized to the production budget (2 vCPU, 2 GB RAM, 20 GB disk, no swap), provisioned by script into the topology the plan proposes for the hosted VM: PostgreSQL 17 on loopback with the two roles from `docker/postgres/init/10-clinic-roles.sh`, the application from a git checkout at a stated commit, uv-managed Python 3.13 with the locked dependencies, gunicorn behind nginx with a self-signed certificate, systemd units and timers, the fail-closed production environment files, the documents root, log rotation and a firewall that admits only 443 (and SSH from the host-only subnet). The plan's proxy is Caddy; the rig uses nginx because the request-size and header behaviour needed here is the same and the owner's PC already had nothing else. That substitution is recorded as a proposal for S11, not a decision.

## Layout

| Path | Runs on | Does |
| --- | --- | --- |
| `host/rig.sh` | PC (Git Bash) | the command line: `prepare`, `up`, `provision <commit>`, `deploy <commit>`, `seed`, `down`, `ip`, `ssh`, `logins`, `status`, `expose`, `unexpose` |
| `host/prepare-base-image.sh` | PC | downloads the pinned Debian cloud image, verifies its SHA-512, converts it to a 20 GB VHDX in a throwaway container |
| `host/make-seed.sh` | PC | cloud-init NoCloud ISO (user `rig`, the rig's SSH key, base packages) |
| `host/New-StagingVm.ps1`, `Remove-StagingVm.ps1`, `Expose-OnLan.ps1` | PC, elevated | the only three scripts that need administrator rights, each run through `Invoke-Elevated.ps1` (one UAC prompt per call) |
| `lib/common.sh` | PC | paths, ssh helpers, the results-file helpers every drill uses |
| `vm/provision.sh` + `vm/files/` | VM, as root | idempotent system provisioning; config files, units, wrappers (`clinic-manage`, `clinic-manage-migrate`, `clinic-python`, `clinic-backup`, `clinic-restore`, `clinic-verify`) |
| `vm/deploy-release.sh` | VM, as root | S11: versioned release in `/srv/clinic/releases/<sha12>` (own locked `.venv`), pre-release recovery set, stop socket and web, atomic symlink switch of `/srv/clinic/app` and `/venv`, migrate as the separate migrator process, collectstatic, `check --deploy`, start, health check, `clinic-audit`; keeps the current and the previous release |
| `vm/rollback-release.sh`, `vm/files/release_compat.py` | VM, as root | code rollback to the previous release after classifying every migration it lacks (`none`/`additive`: switch; `review`: needs `--read-the-migrations`; `breaking`: refused, use the restore boundary) |
| `vm/files/clinic-audit`, `clinic-health` | VM | host posture check (modes, owners, roles, listeners, firewall, timers, `verify_grants --production`); the heartbeat document an off-host watcher reads |
| `monitor/watch_heartbeat.py` | any second machine | standard-library watcher of the heartbeat document and the offsite copy's age; exits non-zero on an alert (no notification is sent) |
| `host/offsite-pull.sh` | PC | the rehearsal "offsite": pull every recovery set to the PC and verify its hash |
| `world/seed_world.py`, `world/totp.py` | VM / PC | the synthetic world and persona accounts; a TOTP code printer |
| `drills/*.sh` | PC | drills (a) to (o) (S11 added h release and rollback, i operations checks, j volume, k contention, l restricted figures, m breaking rollback, n grants negatives as the database superuser in a scratch database, o failed release and failed restore across a reboot); each writes `docs/tasks/s11-operations/evidence (the rig's first drills are in docs/tasks/staging-rig/evidence)/<drill>-<UTC stamp>.md` |

Machine-local state (base image, VM disks, SSH key, recovery key pair, logins, bundles, logs) lives in `C:\ClinicStagingRig` (`RIG_HOME`), never in the repository. Hyper-V on this PC could not open disk files under `%LOCALAPPDATA%` ("is not an existing virtual hard disk file"); the same files open from `C:\ClinicStagingRig`.

## From nothing to a running rig

```bash
deploy/host/rig.sh prepare            # once: base image, SSH key, recovery key pair
deploy/host/rig.sh up                 # fresh VM (UAC prompt)
deploy/host/rig.sh provision HEAD     # system + application at HEAD
deploy/host/rig.sh seed               # synthetic world; logins stored on the PC
deploy/host/rig.sh status
```

Then the drills, in this order: `a_first_deploy.sh` (does `up`, `provision`, `seed` itself), `b_upgrade.sh`, `g_security_probe.sh`, `f_posix_checks.sh`, `rig.sh seed identity,catalogue,purchasing,stock,issues,finance load`, `d_resource_fit.sh`, `e_load.sh`, `c_backup_restore.sh` (needs RAM for a second VM; `C_TARGET=wiped` restores in place, `C_VOLUME_DOCS=60000` first grows the database to volume). `provision.env` needs `MANAGEMENT_SOURCE` (the CIDR ssh is allowed from; `rig.sh` writes the Hyper-V NAT block). `rig.sh down` removes the VM; `RIG_VM_NAME=clinic-staging-restore rig.sh down` removes the restore target.

## Boundaries

- The VM sits behind Hyper-V's NAT "Default Switch". Nothing on the PC's LAN can reach it until `rig.sh expose` adds a port proxy and one firewall rule (Private profile, local subnet) for the phone check; `rig.sh unexpose` removes both.
- The recovery private key stays on the PC (`RIG_HOME/secrets/recovery.key`); the VM holds only the public key, so it cannot read its own backups.
- The rig is not a production dependency: nothing in `src/` references it, the VM has no schedule on the PC, and deleting `C:\ClinicStagingRig` plus the VM removes every trace.
