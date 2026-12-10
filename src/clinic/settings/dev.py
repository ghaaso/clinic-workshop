"""Local development settings: synthetic currency and timezone, local PostgreSQL only."""

from __future__ import annotations

from clinic.settings.base import *  # noqa: F403
from clinic.settings.local import SYNTHETIC_CURRENCY, SYNTHETIC_TIME_ZONE, local_databases

DEBUG = True
# Not a secret: production refuses any key with this prefix.
SECRET_KEY = "dev-only-insecure-key-never-used-in-production"  # noqa: S105
ALLOWED_HOSTS = ["localhost", "127.0.0.1"]
TIME_ZONE = SYNTHETIC_TIME_ZONE
CLINIC_CURRENCY = SYNTHETIC_CURRENCY
DATABASES = local_databases()
