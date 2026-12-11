"""Settings shared by every environment. Environment modules supply secrets and the database.

S01 installs django.contrib.contenttypes, auth and sessions after defining its custom user
model (clinic_identity.User) in the first auth migration's place, as D00-07 required. The
generic Django admin is deliberately not installed (D01-02): capability grants, not staff
flags, decide access. See docs/application/s00-decision-record.md and s01-decision-record.md.
"""

from __future__ import annotations

from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[3]

# Module ownership follows docs/technical-plan/architecture.md ("Module ownership").
CLINIC_MODULES = [
    "clinic.identity",
    "clinic.catalogue",
    "clinic.purchasing",
    "clinic.inventory",
    "clinic.reconciliation",
    "clinic.finance",
    "clinic.people",
    "clinic.reporting",
    "clinic.documents",
    "clinic.operations",
    "clinic.issuing",  # S04 (issues and the bill reference registry)
    "clinic.imports",  # S10 (staged imports, openings, source ledger, cutover)
]

INSTALLED_APPS = [
    # clinic.identity comes before django.contrib.auth so its management commands replace
    # auth's unaudited changepassword and createsuperuser (the earlier app wins).
    "clinic.identity",
    "django.contrib.contenttypes",
    "django.contrib.auth",
    "django.contrib.sessions",
    "django.contrib.staticfiles",
    "clinic.baseline",
    *[module for module in CLINIC_MODULES if module != "clinic.identity"],
    "clinic.ui",
]

MIDDLEWARE = [
    # Outermost, so every response (redirects and error pages included) carries a request id and the
    # security headers, and every request is logged once (S11; clinic/operations/web.py).
    "clinic.operations.web.RequestLogMiddleware",
    "clinic.operations.web.SecurityHeadersMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "clinic.identity.middleware.SessionGuardMiddleware",
    "clinic.ui.middleware.NoStoreMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

# Named accounts only; there is no Django permission or staff concept (docs/application/
# s01-decision-record.md D01-01). Capabilities live in clinic.identity.
AUTH_USER_MODEL = "clinic_identity.User"
AUTHENTICATION_BACKENDS = ["clinic.identity.backends.NamedAccountBackend"]
LOGIN_URL = "/login/"
# The landing route sends a person to the first screen of their global bar (F-S01-4, D01-26).
LOGIN_REDIRECT_URL = "/start/"
AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator",
        "OPTIONS": {"user_attributes": ("username", "full_name")},
    },
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
        "OPTIONS": {"min_length": 12},
    },
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# Server-side sessions in the database; a session is dropped when the account's session
# generation changes (leaver, MFA reset, password change). One hour idle timeout is PROPOSED;
# SESSION_COOKIE_AGE is the only place the idle limit is set (the plan documents disagree:
# 30 minutes in operations-and-costs.md, one hour in identity-and-capabilities.md).
SESSION_ENGINE = "django.contrib.sessions.backends.db"
SESSION_COOKIE_AGE = 60 * 60
SESSION_SAVE_EVERY_REQUEST = True
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_SAMESITE = "Lax"
# No page script reads the token (every form carries it), so scripts need not see the cookie
# either. Hygiene, not protection (F-S01-3, D01-25).
CSRF_COOKIE_HTTPONLY = True

ROOT_URLCONF = "clinic.urls"
WSGI_APPLICATION = "clinic.wsgi.application"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "clinic.ui.context.navigation",
            ]
        },
    }
]

# Only the migrator alias may run migrations; the runtime alias never changes schema.
DATABASE_ROUTERS = ["clinic.routers.MigrationOwnerRouter"]
MIGRATION_DATABASE_ALIAS = "migrator"

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Identity limits (PROPOSED values; docs/application/s01-decision-record.md).
CLINIC_MAX_FAILED_SIGN_INS = 5
CLINIC_LOCKOUT_MINUTES = 15
CLINIC_MAX_DELEGATION_DAYS = 14
CLINIC_MFA_ISSUER = "Clinic"
CLINIC_FOLLOWUP_DAYS = 30
CLINIC_SESSION_MAX_HOURS = 12
# Capabilities for which the clinic has written down a self-approval exception (one person
# making and reviewing a grant). Empty until the owner names some (Q-03); restricted powers
# can never be listed effectively.
CLINIC_SELF_APPROVAL_EXCEPTIONS: frozenset[str] = frozenset()

# Sign-in throttle (identity follow-up, F-S01-1; PROPOSED values, D01-23). Wrong passwords are
# counted per account and source (a device the account signed in on before, else the client
# address), per account and per address; a full counter pauses only what it counts. The pause
# is CLINIC_LOCKOUT_MINUTES; a source that fails while its account is closed to unknown sources
# is spent and paused for CLINIC_SIGNIN_SPENT_MINUTES (PROPOSED: the person's typo costs that
# long on that address; a pool of limit x spent / lockout sources can keep new devices out).
# Keep WINDOW <= LOCKOUT <= SPENT: the pool figure and the tests rely on it.
# CLINIC_MAX_FAILED_SIGN_INS still locks the account itself for wrong second-step codes and
# wrong current passwords, which only a session past the password can send.
CLINIC_SIGNIN_WINDOW_MINUTES = 15
CLINIC_SIGNIN_SOURCE_LIMIT = 5
CLINIC_SIGNIN_ACCOUNT_LIMIT = 10
CLINIC_SIGNIN_ADDRESS_LIMIT = 20
CLINIC_SIGNIN_FORGET_HOURS = 24
CLINIC_SIGNIN_SPENT_MINUTES = 60
CLINIC_SIGNIN_DEVICE_DAYS = 90
# Read the client address from X-Forwarded-For (its last value) instead of REMOTE_ADDR. True
# only behind the proxy, which overwrites the header (production_common.py).
CLINIC_CLIENT_ADDRESS_FROM_PROXY = False

# Password hashing (F-S01-3, D01-24): Django's scrypt with Django's own parameters, which is
# memory-hard and needs no new dependency; existing PBKDF2 hashes still verify and are rewritten
# as scrypt at the person's next correct sign-in. Argon2 needs argon2-cffi (owner decision).
PASSWORD_HASHERS = [
    "django.contrib.auth.hashers.ScryptPasswordHasher",
    "django.contrib.auth.hashers.PBKDF2PasswordHasher",
]

LANGUAGE_CODE = "en"
USE_I18N = False
# Stored timestamps are UTC (timestamptz); TIME_ZONE is the clinic's IANA zone for local dates.
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "var" / "static"

X_FRAME_OPTIONS = "DENY"
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = "same-origin"

# Content-Security-Policy for every response (F-S01-2). The built screens carry no inline script,
# no inline style and no handler attribute: one same-origin stylesheet and one same-origin script,
# clinic/app.js (theme switch and live password rules; every page works without it). operations/
# tests/test_web_hardening.py scans the templates. A new screen that needs more must widen this
# deliberately, not silently.
CLINIC_CONTENT_SECURITY_POLICY = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; form-action 'self'; "
    "frame-ancestors 'none'; base-uri 'none'; object-src 'none'"
)
CLINIC_PERMISSIONS_POLICY = (
    "accelerometer=(), camera=(), geolocation=(), gyroscope=(), magnetometer=(), "
    "microphone=(), payment=(), usb=()"
)

# Logging (F-S11-8): one line per request (id, route, action code, status, timing, opaque account
# id) and warnings and errors, to standard error. Under systemd that is the journal, which the
# host caps by size and age (deploy/vm/files/journald-clinic.conf). No request body, query
# string, header or exception message is ever written (clinic/operations/web.py).
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"clinic": {"()": "clinic.operations.web.ClinicFormatter"}},
    "handlers": {
        "stderr": {"class": "logging.StreamHandler", "formatter": "clinic", "level": "INFO"}
    },
    "loggers": {
        "clinic": {"handlers": ["stderr"], "level": "INFO", "propagate": False},
        "django": {"handlers": ["stderr"], "level": "WARNING", "propagate": False},
    },
    "root": {"handlers": ["stderr"], "level": "WARNING"},
}
