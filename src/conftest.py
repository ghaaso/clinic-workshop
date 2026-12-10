"""Test database setup with separated roles.

pytest-django would create and migrate the test database through ``default`` (the runtime
role, which may not create databases or tables). Instead the migrator alias creates and
migrates it, and ``default`` is pointed at the same database, so every test runs with the
runtime role's production privileges.

Under pytest-xdist each worker has its own test database: ``django_db_modify_db_settings``
(pytest-django) appends the worker id (``_gw0``, ``_gw1``, ...) to the test database names
before they are created, so every connection of a worker, including the race tests' second
connection on another thread, targets that worker's own database. Without xdist the name is
unchanged.
"""

from __future__ import annotations

import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest
from pytest_django.plugin import DjangoDbBlocker

from clinic.devtools.connect_retry import install as install_connect_retry

install_connect_retry()  # a connection Windows refused for socket buffer space is tried again

pytest_plugins = ["clinic.identity.testing", "clinic.catalogue.testing"]


@pytest.fixture(scope="session")
def django_db_setup(
    django_test_environment: None,
    django_db_blocker: DjangoDbBlocker,
    django_db_modify_db_settings: None,
) -> Iterator[None]:
    from django.conf import settings
    from django.db import connections

    migrator = connections[settings.MIGRATION_DATABASE_ALIAS]
    runtime = connections["default"]
    with django_db_blocker.unblock():
        old_name = migrator.settings_dict["NAME"]
        migrator.creation.create_test_db(verbosity=0, autoclobber=True, serialize=False)
        runtime.creation.set_as_test_mirror(migrator.settings_dict)
        settings.DATABASES["default"]["NAME"] = migrator.settings_dict["NAME"]
    yield
    with django_db_blocker.unblock():
        runtime.close()
        migrator.creation.destroy_test_db(old_name, verbosity=0)


@pytest.fixture
def scratch_dir() -> Iterator[Path]:
    """A fresh empty directory, removed afterwards; use it instead of ``tmp_path``.

    pytest's ``tmp_path`` creates "current" symlinks, and on the S00 Windows machine each
    ``os.symlink`` call took about 32 seconds (profiled 3 November 2026).
    """
    with tempfile.TemporaryDirectory(prefix="clinic-test-", ignore_cleanup_errors=True) as path:
        yield Path(path)
