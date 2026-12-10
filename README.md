# Clinic inventory and finance application

A web application for a single small clinic. It covers the medicine catalogue, stock and stock counts, purchases and supplier balances, issuing, expenses, cash receipts and cash close, restricted pay records, data import, and reports for the manager.

The application is in pilot. It has been built and tested with synthetic data only. It has not been validated in a clinic or deployed to production.

## Stack

- Python 3.13, Django 5.2, server-rendered responsive pages
- PostgreSQL 17 (a separate migrator role and runtime role)
- [uv](https://docs.astral.sh/uv/) for dependencies (`uv.lock`)
- pytest, pytest-django, pytest-xdist and Playwright for tests; ruff and mypy (strict) for static checks

## Layout

| Path | Contents |
| --- | --- |
| `src/clinic/` | Django project. One app per area: `catalogue`, `inventory`, `purchasing`, `issuing`, `reconciliation`, `finance`, `people`, `imports`, `reporting`, `identity`, `documents`, `operations`, `ui`. Tests sit beside the code in each app's `tests/` folder. |
| `scripts/check.py` | The full check: lint, format, types, Django checks, migrations, database probe and the test suite |
| `docker/`, `compose.yaml` | Local PostgreSQL 17 for development and tests, and an optional Linux test image |
| `deploy/` | Provisioning, service files and scripts for a single small Linux host, and a local staging VM |
| `docs/application/` | Development guide, roles and capabilities, catalogue import template |
| `docs/technical-plan/ui-state-glossary.md` | Screen and state list that the UI code reads at runtime |

## Quick start

Requires Git, uv and Docker (or your own PostgreSQL 17).

```bash
git clone -c core.longpaths=true https://github.com/ghaaso/clinic-workshop.git clinic
cd clinic
uv sync --locked
cp .env.example .env              # replace every change-me value
docker compose up -d --wait db
uv run --locked playwright install chromium
uv run --locked python manage.py migrate --database migrator --settings=clinic.settings.dev
uv run --locked python scripts/check.py
```

Run the development server:

```bash
uv run --locked python manage.py bootstrap_access syn-owner "SYN Owner" user.manage grant.restricted catalogue.read catalogue.edit stock.read clinic.configure data.export --reason "local development" --settings=clinic.settings.dev
uv run --locked python manage.py runserver --settings=clinic.settings.dev
```

`bootstrap_access` prints a one-time password. Sign in at `http://localhost:8000/login/`.

The [development guide](docs/application/development-guide.md) has the full steps. Some of its links point to design and planning documents that are not part of this repository.

## License

No license has been chosen yet.
