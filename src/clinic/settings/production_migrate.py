"""Production settings for the migration runner only (D00-16).

Same validation as the web settings plus the migrator role's credentials, which add the
``migrator`` alias. Use only for ``manage.py migrate --database migrator`` in a short-lived
process; never as the web process's DJANGO_SETTINGS_MODULE.
"""

from __future__ import annotations

from clinic.settings.base import *  # noqa: F403
from clinic.settings.production_common import production_settings

globals().update(production_settings("migrate"))
