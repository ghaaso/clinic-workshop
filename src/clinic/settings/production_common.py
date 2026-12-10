"""Production settings shared by the web process and the migration runner (never imported alone).

Both production modules call :func:`production_settings`, which validates the process
environment for their purpose and returns every setting they define. Neither reads a .env
file or has defaults for secrets, timezone or currency.
"""

from __future__ import annotations

import os
from typing import Literal

from clinic.settings.environment import database_settings, validate_production


def production_settings(purpose: Literal["web", "migrate"]) -> dict[str, object]:
    config = validate_production(os.environ, purpose=purpose)
    return {
        "DEBUG": False,
        "SECRET_KEY": config.secret_key,
        "ALLOWED_HOSTS": list(config.allowed_hosts),
        "TIME_ZONE": config.time_zone,
        "CLINIC_CURRENCY": config.currency,
        "DATABASES": database_settings(config.database),
        # Attachments live outside the code tree in a directory S11 provisions (G03-04).
        "CLINIC_DOCUMENTS_ROOT": config.documents_root,
        # TLS terminates at the Caddy proxy on the same host (architecture.md, deployment).
        "SECURE_PROXY_SSL_HEADER": ("HTTP_X_FORWARDED_PROTO", "https"),
        "SECURE_SSL_REDIRECT": True,
        "SESSION_COOKIE_SECURE": True,
        "CSRF_COOKIE_SECURE": True,
        "SECURE_HSTS_SECONDS": 31_536_000,
        "SECURE_HSTS_INCLUDE_SUBDOMAINS": False,
        "SECURE_HSTS_PRELOAD": False,
        # No domain is chosen yet (Q-10, Q-13): subdomain HSTS and preload are decided with
        # hosting in S11. Every other deploy check must pass (test_production_fail_closed.py).
        "SILENCED_SYSTEM_CHECKS": ["security.W005", "security.W021"],
        # The sign-in throttle counts by client address; behind the proxy that is the
        # X-Forwarded-For value the proxy writes in place of any the client sent (D01-23).
        "CLINIC_CLIENT_ADDRESS_FROM_PROXY": True,
    }
