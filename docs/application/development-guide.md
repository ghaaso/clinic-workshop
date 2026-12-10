# Development guide (clinic application)

For a second maintainer starting from a fresh Windows, macOS or Linux machine. Written in S00 (2 November 2026) and followed on the S00 Windows 11 machine; it has not yet been followed by another person or on another machine. Layout and rules: [conventions](conventions.md). Pins and licenses: [manifest](version-license-manifest.md). Why things are this way: [S00 decision record](s00-decision-record.md).

Nothing here creates a provider account, buys anything, deploys, or touches real clinic data. Only synthetic data is used.

## 1. Install the tools (user level)

| Tool | Version | Windows (S00 machine, exact commands used) | macOS / Linux |
| --- | --- | --- | --- |
| Git | any recent | already installed | package manager |
| uv | 0.13 or later | `winget install --id astral-sh.uv --exact --scope user` | see the uv documentation's standalone installer, or `pipx install uv` |
| Python | 3.13.18 | `uv python install 3.13` (uv-managed, under `%APPDATA%\uv\python`) | same |
| Docker Desktop (or Docker Engine) | engine running | start Docker Desktop and wait until `docker ps` works | same, or Docker Engine with the Compose plugin |

On the S00 machine winget placed `uv.exe` under `%LOCALAPPDATA%\Microsoft\WinGet\Packages\astral-sh.uv_Microsoft.Winget.Source_8wekyb3d8bbwe\`; open a new terminal so the updated `PATH` applies, or call it by that path. `uv python install 3.13` printed a harmless "Missing expected target directory for Python minor version link" message on that machine; `uv python find 3.13` still returned the installed interpreter.

Removal, if needed: `uv python uninstall 3.13`, `winget uninstall astral-sh.uv`, and `docker compose down -v` (step 3) to delete the local database volume.

## 2. Get the code and the environment

```bash
git clone -c core.longpaths=true <this repository> clinic
cd clinic
uv sync --locked
```

On Windows keep `-c core.longpaths=true` (it applies to this clone only): the repository's workflow evidence under `output/coding-workflow/` has deep paths, and in the S00 rehearsal a plain clone into a long folder path failed with "Filename too long". **Also clone to a short root** (about 100 characters or fewer, for example `C:\src\clinic`): `core.longpaths` fixes only Git, and Windows refuses to load DLLs from paths longer than about 260 characters. In the S01 rehearsal (3 November 2026) a clone under a 208-character root installed fine but `migrate` failed with `Error loading psycopg2 or psycopg module` (underneath: `DLL load failed while importing pq: The filename or extension is too long`); the same clone at a 42-character root passed. [Rehearsal record](../tasks/s01-catalogue/evidence/second-maintainer-rehearsal-2026-11-03.md).

`uv sync --locked` creates `.venv` with exactly the versions in `uv.lock` and refuses to run if `pyproject.toml` and the lockfile disagree.

Create your untracked `.env` from the template and replace every `change-me` value with its own generated password (three values: the admin, runtime and migrator passwords, so run the command three times; put a value containing `$` or a backslash in single quotes, because Docker Compose reads it differently otherwise and the file reader refuses it):

```bash
cp .env.example .env
uv run --locked python -c "import secrets; print(secrets.token_urlsafe(24))"
```

Never commit `.env`; Git ignores it. Production never reads it.

## 3. Start the local PostgreSQL 17

```bash
docker compose up -d --wait db
```

On first start of an empty volume, `docker/postgres/init/10-clinic-roles.sh` creates the two application roles from `.env`:

- `clinic_migrator` owns the `clinic` database and runs migrations (it may create local test databases);
- `clinic_runtime` is what the application connects as; it can read and write rows but cannot change the schema.

The port is published on `127.0.0.1` only (default `55432`). To run a second database beside another checkout's, set a different `CLINIC_DB_PORT` and `CLINIC_DB_NAME` in this checkout's `.env` and start it with a separate Compose project name: `docker compose -p <name> up -d --wait db` (the `-p` flag overrides the project name in `compose.yaml`, so containers and volumes cannot collide). If you change role names or passwords after the first start, recreate the volume: `docker compose down -v` then `docker compose up -d --wait db`.

The container runs PostgreSQL with `fsync`, `synchronous_commit` and `full_page_writes` off (set in `compose.yaml`; development and test only, because it holds nothing but synthetic data and the parallel check makes many real commits; production provisioning under `deploy/` is separate and keeps PostgreSQL's durable defaults). A container created before this change keeps its old settings: run `docker compose up -d --wait db` again (add `-p <name>` if you use a separate project name) to recreate it with the data volume kept.

Alternative without Docker: install PostgreSQL 17 yourself, then run the statements in the init script as an administrator with the same names and passwords as your `.env`.

## 4. Apply migrations and run the check

```bash
uv run --locked python manage.py migrate --database migrator --settings=clinic.settings.dev
uv run --locked python scripts/check.py
```

`manage.py` has no default settings: every command needs `--settings=clinic.settings.dev` (or `DJANGO_SETTINGS_MODULE`), otherwise it exits with status 2. In production the web process uses `clinic.settings.production`, which holds only the runtime role's credentials; migrations run as a separate one-off process with `DJANGO_SETTINGS_MODULE=clinic.settings.production_migrate`, the only settings with the migrator alias. Migrations run only on the `migrator` alias. Plain `migrate` uses the runtime alias: it runs no operations (on the S00 machine it printed "No migrations to apply."), and the runtime role cannot create or write the migration history table.

`scripts/check.py` is the application gate. It runs, in order: ruff lint, ruff format check, mypy (strict, with django-stubs), Django system checks, the missing-migrations check, a database probe (both roles connect, server major version 17, roles distinct and not superusers), then pytest in two passes against fresh test databases on the real server: a parallel pass (pytest-xdist, 6 workers by default, each worker with its own database) for every test not marked `serial`, then a single-process pass for the tests marked `serial` (the two-connection race tests, timing assertions, and tests that cannot run under xdist), and it proves from the recorded test ids that together the two passes ran every test exactly once. Test databases are named `test_<name>_<hash of the checkout path>` (and `_gw0`, `_gw1`, ... per worker), so two checkouts sharing one container cannot touch each other's; leftovers of the older names `test_<name>` and `test_<name>_gw<N>` may be dropped by hand. It prints `CHECK PASSED` and exits 0 only if every step passed, at least one test ran, and **no test was skipped or xfailed**. A missing database is a failure, never a skip. It takes no arguments. Two environment variables tune it: `CLINIC_CHECK_WORKERS` (default 6, or half the logical processors if that is fewer; `0` runs everything in one process; at most 32) and `CLINIC_CHECK_STALL_SECONDS` (default 600: a pass that records no test progress for that long is killed and the check fails with a message naming the pass). A full run takes about five minutes on the owner's PC (about 14 minutes before the parallel runner). Every step runs in a controlled environment: inherited `PYTHON*`, `PYTEST_*` and `DJANGO_*` variables are dropped, plugin autoloading is off and the settings are always `clinic.settings.test`; xpassed and deselected tests also fail the check.

The test step takes a lock shared by every checkout on this machine, so at most two checkouts run their tests at once (two slot files, `TEST_SLOTS` in `check.py`; several full runs at once overloaded the owner's PC), and a second check of a checkout that is already being checked is refused at once: an operating-system file lock on `check.lock` inside the repository's common git directory (`<repository>/.git/clinic-check/`, found with `git rev-parse --git-common-dir`, so every worktree of the repository shares it), released automatically if the check is killed. Pytest and its workers are started inside a Windows job object that is killed with the check (on Linux the pytest process gets a parent-death signal), they are killed on every exit path of the wait, and SIGTERM, SIGHUP and Ctrl-Break stop the check cleanly. The summary names the lock file. A check that has to wait prints who holds the lock, once a minute, and gives up after 45 minutes (`CLINIC_CHECK_LOCK_WAIT_SECONDS`, in seconds) with the test step failed and not run. `CLINIC_CHECK_NO_LOCK=1` skips the lock for a deliberate case; the summary then says `machine-wide test lock SKIPPED`. The other steps are not locked. The worker count defaults to 6 or half the logical processors if fewer, so one check leaves room for the staging VM and other sessions. Not excluded by the lock: a second clone of the repository, another user account, and a check run with `CLINIC_CHECK_NO_LOCK`. A pass that records no test event for `CLINIC_CHECK_STALL_SECONDS` (600) is killed, which includes one single test longer than that.

The second slot is offered only while at least 8 GiB of physical memory is available (read when a check asks); otherwise a check waits for the first slot, and the summary says which rule applied.

**Container mode (optional).** `CLINIC_CHECK_MODE=container uv run --locked python scripts/check.py` runs all seven steps in a Linux container (Debian 12) on the network of this checkout's database container; the summary says `mode: container`. The working tree (tracked files plus untracked files git does not ignore, as on disk) is copied in and verified by hash, so uncommitted work is tested; nothing is mounted. Build the image once, and again after a change to `uv.lock`, `pyproject.toml` or `docker/tests/`: `uv run --locked python scripts/test_image.py build` (about 2.3 GB; it downloads from Docker Hub, PyPI, Debian and Playwright). The check never builds or pulls an image and never falls back to the native mode. The native mode stays the gate: it is the only one that exercises the Windows branches, including the code that makes the container die with the check, so run it whenever `src/clinic/devtools/` changes. Record of the design and its limits: [Linux test runner](../tasks/linux-test-runner/task.md).

Useful while working (not a substitute for the gate):

```bash
uv run --locked pytest src/clinic/shared -q
uv run --locked ruff format .
```

## 4a. Install the test browser once (Chromium for Playwright)

One test (`src/clinic/ui/tests/test_browser_layout.py`) loads the S01 screens, the cover list, the sign-in page and the forbidden page into headless Chromium at 375 and 1280 pixels and fails on horizontal overflow, on more than four regions or fields as rendered, or on tables that do not stack at phone width. It needs the browser, which is downloaded once per machine and is not in `uv.lock`:

```bash
uv run --locked playwright install chromium
```

It downloads Chromium, its headless shell and ffmpeg into a user-level cache (about 720 MB on Windows: `%LOCALAPPDATA%\ms-playwright`; `~/.cache/ms-playwright` on Linux; on a Linux machine without the system libraries add `--with-deps`, which needs administrator rights). Until it is installed the test fails with this command in its message; it is never skipped, because the check counts a skipped test as a failure, so install it before the first `scripts/check.py` run. Details and licenses: [manifest](version-license-manifest.md).

## 5. Everyday commands

| Task | Command |
| --- | --- |
| Add or upgrade a dependency | edit `pyproject.toml`, then `uv lock` and `uv sync --locked`; regenerate the manifest with `uv run --locked python scripts/license_manifest.py` and update [the manifest](version-license-manifest.md) |
| New migration for a module | `uv run --locked python manage.py makemigrations <app_label> --settings=clinic.settings.dev`; its first migration must depend on `("baseline", "0001_initial")` |
| Development server | `uv run --locked python manage.py runserver --settings=clinic.settings.dev` (S01 pages: sign in at `/login/`; see the first-run steps below) |
| Stop the database | `docker compose stop db` |
| Production settings smoke test | covered by the check (`src/clinic/settings/tests/test_production_fail_closed.py`) |
| Run one test file or directory while working | `uv run --locked pytest src/clinic/shared -q` runs in one process (no `-n`); add `-p xdist.plugin -n 4` only if you want workers, and expect `test_<name>_gw<N>` databases |

## 5a. First run of the application (S01, synthetic data only)

```bash
uv run --locked python manage.py migrate --database migrator --settings=clinic.settings.dev
uv run --locked python manage.py bootstrap_access syn-owner "SYN Owner" user.manage grant.restricted catalogue.read catalogue.edit stock.read clinic.configure data.export --reason "local development" --settings=clinic.settings.dev
uv run --locked python manage.py runserver --settings=clinic.settings.dev
```

`bootstrap_access` prints a one-time temporary password. Open `http://localhost:8000/login/`, sign in, choose your own password, and set up the second step (the privileged capabilities need it): add the key shown to an authenticator app, or compute a code with `clinic.identity.totp`. Console tools for the maintainer: `explain_access <username>` (every grant and cover of a person and why), `reset_mfa`, `reset_password` and `unlock_account`, each `<username> --reason "..."` (audited break-glass recovery; Django changepassword and createsuperuser are disabled), `bootstrap_access` (idempotent). Recovery procedures: [identity and capabilities](identity-and-capabilities.md).

Seed fixtures are the synthetic ones only: `loaddata` refuses any file not named `synthetic_<slug>.json` or any label not starting `SYN-`, and must be told the schema-owner alias: `manage.py loaddata <file> --database migrator --settings=clinic.settings.dev`.

## 6. Repository hook (documents)

The repository's pre-commit hook runs the documentation workflow checker, not the application gate. Configure it once per clone as the [command catalogue](../agentic-coding/command-catalogue.md) describes (`core.hooksPath` and `clinicWorkflow.python`). Run `scripts/check.py` yourself before committing application changes.
