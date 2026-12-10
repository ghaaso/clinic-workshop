"""Test settings: the real local PostgreSQL 17 server, synthetic currency and timezone.

Tests run as the runtime role on ``default``; the test database is created and migrated by
the migrator role (see src/conftest.py), so tests see production-like privileges.
"""

from __future__ import annotations

from django.core.exceptions import ImproperlyConfigured

from clinic.devtools.checkout_tag import BadCheckoutTag, tag_for
from clinic.settings.base import *  # noqa: F403
from clinic.settings.base import BASE_DIR
from clinic.settings.local import SYNTHETIC_CURRENCY, SYNTHETIC_TIME_ZONE, local_databases

DEBUG = False
# Not a secret: production refuses any key with this prefix.
SECRET_KEY = "test-only-insecure-key-never-used-in-production"  # noqa: S105
ALLOWED_HOSTS = ["testserver"]
TIME_ZONE = SYNTHETIC_TIME_ZONE
CLINIC_CURRENCY = SYNTHETIC_CURRENCY
DATABASES = local_databases()
# A fast hasher keeps the identity tests quick. Every other environment hashes with scrypt
# (base.PASSWORD_HASHERS); no throttle or timing test runs with that hasher.
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]

# The test databases are named per checkout, `test_<name>_<checkout>` (and pytest-xdist adds
# `_gw0`, `_gw1`, ... for each worker), so two worktrees that share one PostgreSQL container
# cannot create, drop or clobber each other's test databases. The tag is a hash of this
# checkout's path, not a random value (in the check's container mode the host passes its own tag
# in CLINIC_TEST_CHECKOUT_TAG, because every checkout has the same path inside the container).
# Test databases left by the older, unsuffixed names (`test_<name>`, `test_<name>_gw<N>`) are not
# touched by anything and may be dropped by hand.
try:
    _CHECKOUT_TAG = tag_for(BASE_DIR)
except BadCheckoutTag as _error:
    raise ImproperlyConfigured(str(_error)) from None
for _alias in DATABASES.values():
    _test_name = f"test_{_alias['NAME']}_{_CHECKOUT_TAG}"
    # PostgreSQL cuts identifiers at 63 BYTES, and replacement workers can pass gw99: reserve gw999
    if len(_test_name.encode()) + len("_gw999") > 63:
        raise ImproperlyConfigured(
            f"CLINIC_DB_NAME {_alias['NAME']!r} is too long: the test database name "
            f"{_test_name!r} plus a worker suffix must fit in 63 bytes"
        )
    _alias["TEST"] = {"NAME": _test_name}
