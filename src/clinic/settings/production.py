"""Production settings for the web process and jobs: fail closed, runtime role only.

Importing this module validates the process environment and raises ImproperlyConfigured,
naming every missing, placeholder or synthetic value, before Django can serve anything. The
migrator credentials must not be in this process's environment; the ``migrator`` alias does
not exist here, so this process cannot run migrations (D00-16).
"""

from __future__ import annotations

from clinic.settings.base import *  # noqa: F403
from clinic.settings.production_common import production_settings

globals().update(production_settings("web"))
