"""Settings for both processes, web and worker (TR-ARC-01).

Every value that differs between machines or is secret comes from an environment
variable (TR-ENV-04, TR-SEC-10). `.env.example` lists them all; a local `.env` file is
read if present and is never committed. Real environment variables win over `.env`.
"""

import os
from pathlib import Path
from typing import Any

from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent.parent

load_dotenv(BASE_DIR / ".env")


def env(name: str, default: str | None = None) -> str:
    """Read one environment variable; stop with a clear message if a required one is missing."""
    value = os.environ.get(name, default)
    if value is None:
        raise ImproperlyConfigured(f"Set the environment variable {name} (see .env.example).")
    return value


def checked_secret_key(value: str) -> str:
    """TR-SEC-10: refuse the secret key of .env.example, which anyone can read in git.
    `tasks.py setup` writes a random one into a new .env. The message never shows the value."""
    if value == "change-me":
        raise ImproperlyConfigured(
            "DJANGO_SECRET_KEY still has the placeholder value of .env.example. Set a random "
            "value (`uv run python tasks.py setup` writes one into a new .env)."
        )
    return value


SECRET_KEY = checked_secret_key(env("DJANGO_SECRET_KEY"))
DEBUG = env("DJANGO_DEBUG", "false").lower() == "true"
ALLOWED_HOSTS = env("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1").split(",")

INSTALLED_APPS = [
    # Django's admin app with the project's admin site: system admins only, signed in with
    # the organisation ID like the API (L-01, TR-SEC-01, TR-SEC-02; campus/accounts/admin_site.py).
    "campus.accounts.admin_apps.CampusAdminConfig",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.postgres",
    "ninja",  # serves the Swagger UI files locally (TR-API-08)
    "campus.core",
    "campus.accounts",
    # Module apps (decision note 001). Each owns its tables and migrations, and registers
    # its outbox handlers, jobs and schedules in its own AppConfig.ready().
    "campus.admissions",  # CI-M1
    "campus.finance",  # CI-M4
    "campus.timetable",  # CI-M2
    "campus.faculty",  # CI-M7
    "campus.comms",  # CI-M3
    # The website: pages that call the API from the browser (REQ-GEN-14, campus/web/CLAUDE.md).
    "campus.web",
    # The composition root: no models; installed so that manage.py finds seed_demo
    # (decision note 003).
    "campus.config",
]

MIDDLEWARE = [
    # TR-NFR-05: first, so every later log line and error body can carry the request id.
    "campus.core.middleware.RequestIdMiddleware",
    # TR-SEC-05: answers allowed cross-origin preflights before any database work.
    "campus.core.cors.CorsMiddleware",
    # TR-API-06: a wrong method on an API route gets the error body (405 METHOD_NOT_ALLOWED).
    # Inside the two above, so its answer still gets the request id and the CORS headers.
    "campus.core.middleware.ApiMethodNotAllowedMiddleware",
    # TR-SEC-05: a path or cookie holding the NUL character is refused (400) before the
    # session is read from the database.
    "campus.core.middleware.NulCharacterMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    # TR-DAT-06, TR-DAT-07: opens the request transaction and sets app.org_id from the
    # session. It sits before AuthenticationMiddleware because the user row itself is
    # protected by row-level security.
    "campus.core.middleware.OrganizationMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "campus.config.urls"
WSGI_APPLICATION = "campus.config.wsgi.application"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

# Database (TR-STK-04, TR-DAT-07). Two logins to the same database:
# - "default": the application role. Web, worker and tests use it. It owns no table and
#   has no BYPASSRLS, so row-level security always applies to it.
# - "owner": the owner role. Only `manage.py migrate` uses it
#   (campus/core/management/commands/migrate.py).
_database: dict[str, Any] = {
    "ENGINE": "django.db.backends.postgresql",
    "HOST": env("CAMPUS_DB_HOST", "localhost"),
    "PORT": env("CAMPUS_DB_PORT", "5432"),
    "NAME": env("CAMPUS_DB_NAME", "campus"),
    # TR-TST-03: tests create this database; parallel agents each set their own name.
    "TEST": {"NAME": env("CAMPUS_TEST_DB_NAME", "test_campus")},
}
DATABASES: dict[str, dict[str, Any]] = {
    "default": {
        **_database,
        "USER": env("CAMPUS_DB_APP_USER", "campus_app"),
        "PASSWORD": env("CAMPUS_DB_APP_PASSWORD"),
    },
    "owner": {
        **_database,
        "TEST": dict(_database["TEST"]),
        "USER": env("CAMPUS_DB_OWNER_USER", "campus_owner"),
        "PASSWORD": env("CAMPUS_DB_OWNER_PASSWORD"),
    },
}
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Accounts (REQ-GEN-03, TR-SEC-01)
AUTH_USER_MODEL = "accounts.User"
AUTHENTICATION_BACKENDS = ["campus.accounts.backends.OrganizationEmailBackend"]
# auth.W004: email is unique per organisation, not globally (docs/03 §3.2 app_user);
# the backend above finds the user inside the organisation set for the transaction.
SILENCED_SYSTEM_CHECKS = ["auth.W004"]
PASSWORD_HASHERS = [
    "django.contrib.auth.hashers.Argon2PasswordHasher",  # TR-SEC-01: Argon2id
]
# Django's standard password checks, used when POST /admin/users sets a password.
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]
# TR-SEC-01: the session ends 10 hours after sign-in. Cookies are Secure, HttpOnly and
# SameSite everywhere, also in local development: browsers accept Secure cookies from
# http://localhost, so there is no setting that turns Secure off.
SESSION_COOKIE_AGE = 10 * 60 * 60
SESSION_COOKIE_SECURE = True
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_SECURE = True

# TR-SEC-05: strict CORS allow-list (campus/core/cors.py). Empty: no other origin may call
# the API from a browser. An origin added here is also trusted by the CSRF check.
CORS_ALLOWED_ORIGINS: list[str] = []
CSRF_TRUSTED_ORIGINS = CORS_ALLOWED_ORIGINS

# TR-SEC-08: the rate limits count a caller who is not signed in by the address of the
# connection (REMOTE_ADDR). 0 means no proxy in front, as in the local demo (L-16), so an
# X-Forwarded-For header, which any caller can write, is ignored. A deployment behind
# proxies must set this to their number (campus/core/throttles.py).
NINJA_NUM_PROXIES = 0

# TR-SEC-06: uploaded files, outside the web root and never served directly
# (campus/core/files.py). The default folder is ignored by git.
UPLOAD_ROOT = Path(env("CAMPUS_UPLOAD_DIR", str(BASE_DIR / "uploads")))
# Django writes uploads over 2.5 MB to a temporary file before the endpoint sees them. Its
# default folder is the system temp folder, which is on C: on Windows (owner rule: nothing
# on C:), so it is a folder under the project's ignored .tmp. The folder must exist.
FILE_UPLOAD_TEMP_DIR = str(BASE_DIR / ".tmp" / "upload-temp")
Path(FILE_UPLOAD_TEMP_DIR).mkdir(parents=True, exist_ok=True)

# Demo people of `manage.py seed_demo` (docs/02 §13, decision note 003). Optional: without
# it they get unusable passwords and cannot sign in. Secret (TR-SEC-10): never printed,
# never committed; it must pass AUTH_PASSWORD_VALIDATORS.
DEMO_PASSWORD = env("CAMPUS_DEMO_PASSWORD", "") or None

# Website (REQ-GEN-14): the organisation ID filled in on the sign-in page /app/login.
# Optional; empty means the person types it (campus/web/views.py).
CAMPUS_WEB_ORG_ID = env("CAMPUS_WEB_ORG_ID", "")

# Time (TR-DAT-03): stored and processed in UTC; each organisation has its own display
# time zone (Organization.time_zone, Asia/Kolkata for the reference scenario).
LANGUAGE_CODE = "en-gb"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"

# Email (TR-INT-03, TR-STK-10): Mailpit on this machine.
EMAIL_HOST = env("CAMPUS_EMAIL_HOST", "localhost")
EMAIL_PORT = int(env("CAMPUS_EMAIL_PORT", "1025"))
DEFAULT_FROM_EMAIL = env("CAMPUS_EMAIL_FROM", "campus@example.test")

# Logging (TR-NFR-05): one JSON object per line, each with the request id.
# TR-SEC-15: the masking filter runs on every line before it is written.
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {
        "request_id": {"()": "campus.core.request_id.RequestIdFilter"},
        "masking": {"()": "campus.core.masking.MaskingFilter"},
    },
    "formatters": {
        "json": {
            "()": "pythonjsonlogger.json.JsonFormatter",
            "format": "%(levelname)s %(name)s %(message)s",
            "timestamp": True,
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "json",
            "filters": ["request_id", "masking"],
        },
    },
    "root": {"handlers": ["console"], "level": env("CAMPUS_LOG_LEVEL", "INFO")},
    "loggers": {
        "django": {"handlers": ["console"], "level": "INFO", "propagate": False},
    },
}
