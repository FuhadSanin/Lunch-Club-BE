"""Settings come from environment variables only; see .env.example for the full list."""

import os
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlsplit

BASE_DIR = Path(__file__).resolve().parent.parent


def env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, default)
    if value is None:
        raise RuntimeError(f"Missing required environment variable {name}")
    return value


def env_bool(name: str, default: bool = False) -> bool:
    return os.environ.get(name, str(default)).lower() in {"1", "true", "yes"}


SECRET_KEY = env("DJANGO_SECRET_KEY")
DEBUG = env_bool("DJANGO_DEBUG")
ALLOWED_HOSTS = env("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1").split(",")

# Sign-in is Firebase-only, so Django's auth, admin and session apps are not installed.
INSTALLED_APPS = [
    "django.contrib.postgres",  # ArrayField, for people's permissions
    "rest_framework",
    "apps.core",
    "apps.accounts",
    "apps.oauth",
    "apps.lunches",
    "apps.ordering",
    "apps.catalog",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.middleware.common.CommonMiddleware",
    # DRF views use bearer tokens, not cookies, so skip CSRF; anything else doesn't.
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"


def database_from_url(url: str) -> dict:
    """A hosted Postgres (Neon, Supabase, Vercel Postgres) gives one URL; its pooler
    ends each connection with the request, so nothing is kept open between them."""
    parts = urlsplit(url)
    options = dict(parse_qsl(parts.query))
    return {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": unquote(parts.path.lstrip("/")),
        "USER": unquote(parts.username or ""),
        "PASSWORD": unquote(parts.password or ""),
        "HOST": parts.hostname or "",
        "PORT": str(parts.port or 5432),
        "OPTIONS": {"sslmode": options.get("sslmode", "require")},
        "CONN_MAX_AGE": 0,
    }


DATABASE_URL = env("DATABASE_URL", "")
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": env("DB_NAME", "lunch"),
        "USER": env("DB_USER", "lunch"),
        "PASSWORD": env("DB_PASSWORD", ""),
        # On Cloud Run this is the Cloud SQL socket dir:
        # /cloudsql/<project>:<region>:<instance>
        "HOST": env("DB_HOST", "localhost"),
        "PORT": env("DB_PORT", "5432"),
        "CONN_MAX_AGE": 60,
        **(database_from_url(DATABASE_URL) if DATABASE_URL else {}),
        "ATOMIC_REQUESTS": True,
        "CONN_HEALTH_CHECKS": True,
    }
}

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
USE_TZ = True
TIME_ZONE = "Asia/Kolkata"
LANGUAGE_CODE = "en-in"

AUTHENTICATION_CLASSES = [
    "apps.accounts.auth.ApiTokenAuthentication",
    "apps.accounts.auth.FirebaseAuthentication",
]
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": AUTHENTICATION_CLASSES,
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "DEFAULT_RENDERER_CLASSES": ["rest_framework.renderers.JSONRenderer"],
    "DEFAULT_PARSER_CLASSES": ["rest_framework.parsers.JSONParser"],
    "UNAUTHENTICATED_USER": None,
    # Every error is a sentence a person can act on (see apps.core.errors).
    "EXCEPTION_HANDLER": "apps.core.errors.exception_handler",
    # Per signed-in person. An endpoint with its own, tighter limit names a
    # `throttle_scope` (places and restaurants call outside services whose quotas and
    # patience are limited).
    "DEFAULT_THROTTLE_CLASSES": [
        "apps.core.throttling.UserThrottle",
        "apps.core.throttling.ScopedThrottle",
    ],
    "DEFAULT_THROTTLE_RATES": {
        "user": env("THROTTLE_USER", "600/min"),
        "catalog": env("THROTTLE_CATALOG", "60/min"),
        "places": env("THROTTLE_PLACES", "60/min"),
        "join": env("THROTTLE_JOIN", "20/min"),
        # by address, for the sign-in endpoints anyone can reach
        "oauth_register": env("THROTTLE_OAUTH_REGISTER", "20/hour"),
        "oauth_authorize": env("THROTTLE_OAUTH_AUTHORIZE", "60/min"),
        "oauth_token": env("THROTTLE_OAUTH_TOKEN", "60/min"),
    },
}

# Rate-limit counters. In memory is enough on one server; with several (serverless), set
# THROTTLE_CACHE=database so they share one count (the table comes from a migration).
CACHES = {
    "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
    "throttle": (
        {
            "BACKEND": "apps.core.throttling.FailOpenDatabaseCache",
            "LOCATION": "django_throttle_cache",
        }
        if env("THROTTLE_CACHE", "memory") == "database"
        else {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "throttle",
        }
    ),
}

# Local development only: requests without a token act as this person
# (apps.accounts.auth).
DEV_AUTH_EMAIL = env("DEV_AUTH_EMAIL", "")
if DEV_AUTH_EMAIL:
    if not DEBUG:
        raise RuntimeError(
            "DEV_AUTH_EMAIL is for local development; it needs DJANGO_DEBUG=true."
        )
    AUTHENTICATION_CLASSES.append("apps.accounts.auth.DevAuthentication")

SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
# HTTPS only outside local development. Cloud Run's health checks arrive over plain
# HTTP inside Google's network, so /healthz is never redirected.
SECURE_SSL_REDIRECT = env_bool("SECURE_SSL_REDIRECT", not DEBUG)
SECURE_REDIRECT_EXEMPT = [r"^healthz$"]
SECURE_HSTS_SECONDS = int(env("SECURE_HSTS_SECONDS", "0" if DEBUG else "2592000"))
CSRF_COOKIE_SECURE = not DEBUG
SESSION_COOKIE_SECURE = not DEBUG
# These cover every subdomain and are hard to undo, so they are the domain owner's call.
SECURE_HSTS_INCLUDE_SUBDOMAINS = env_bool("SECURE_HSTS_INCLUDE_SUBDOMAINS")
SECURE_HSTS_PRELOAD = env_bool("SECURE_HSTS_PRELOAD")
SILENCED_SYSTEM_CHECKS = ["security.W005", "security.W021"]

# --- Google Cloud / Firebase -------------------------------------------------
GCP_PROJECT = env("GCP_PROJECT", "")
GCP_REGION = env("GCP_REGION", "asia-south1")
# The Firebase project whose sign-in tokens the API accepts.
FIREBASE_PROJECT_ID = env("FIREBASE_PROJECT_ID", GCP_PROJECT)

# When off (local dev, tests) background jobs run inline and the live board is not
# written.
CLOUD_TASKS_ENABLED = env_bool("CLOUD_TASKS_ENABLED")
CLOUD_TASKS_QUEUE = env("CLOUD_TASKS_QUEUE", "lunch-jobs")
# Public URL of this service; Cloud Tasks posts to
# {TASKS_BASE_URL}/internal/tasks/<name>.
TASKS_BASE_URL = env("TASKS_BASE_URL", "")
# Service account that Cloud Tasks signs its OIDC tokens with.
TASKS_SERVICE_ACCOUNT = env("TASKS_SERVICE_ACCOUNT", "")
FIRESTORE_ENABLED = env_bool("FIRESTORE_ENABLED")
# Refuse to run when the database role can skip row-level security (a superuser, or
# Neon's default owner). Turn on once DATABASE_URL uses the role `manage.py
# create_app_role` makes.
REQUIRE_RLS = env_bool("REQUIRE_RLS")
PUSH_ENABLED = env_bool("PUSH_ENABLED")
# A Firebase service-account key (the JSON itself) for sending push where the host has
# no service account of its own, like Vercel. Keep it in a secret, never in git.
FIREBASE_CREDENTIALS_JSON = env("FIREBASE_CREDENTIALS_JSON", "")

# Web app address, used for links in notifications.
APP_URL = env("APP_URL", "http://localhost:5173")
# This API's own public address: the "issuer" assistants find in its sign-in metadata.
# Empty: taken from the request.
API_PUBLIC_URL = env("API_PUBLIC_URL", "")

# Signing in assistants (apps/oauth): how long each piece lives.
OAUTH_ACCESS_TOKEN_SECONDS = int(env("OAUTH_ACCESS_TOKEN_SECONDS", "3600"))
OAUTH_REFRESH_TOKEN_DAYS = int(env("OAUTH_REFRESH_TOKEN_DAYS", "30"))
OAUTH_REQUEST_MINUTES = int(env("OAUTH_REQUEST_MINUTES", "10"))
OAUTH_CODE_SECONDS = int(env("OAUTH_CODE_SECONDS", "120"))

# --- Ordering ----------------------------------------------------------------
# Swiggy's multi-restaurant checkout takes at most this many restaurants per order.
MAX_RESTAURANTS_PER_ORDER = int(env("MAX_RESTAURANTS_PER_ORDER", "5"))
ORDER_PROVIDER = env("ORDER_PROVIDER", "apps.ordering.providers.manual.ManualProvider")
# A placement attempt that has not finished in this time is treated as crashed.
PLACEMENT_LEASE_SECONDS = int(env("PLACEMENT_LEASE_SECONDS", "600"))
DELIVERY_POLL_SECONDS = int(env("DELIVERY_POLL_SECONDS", "300"))

# --- Swiggy order bot (apps.ordering.providers.swiggy_web) ---------------------
# Attach to a Chrome the host is logged in to (started with --remote-debugging-port),
# e.g. http://127.0.0.1:9222. If empty, a Chromium with its own saved login is launched.
SWIGGY_BOT_CDP_URL = env("SWIGGY_BOT_CDP_URL", "")
SWIGGY_BOT_PROFILE_DIR = env("SWIGGY_BOT_PROFILE_DIR", "swiggy_browser_profile")
SWIGGY_BOT_HEADLESS = env_bool("SWIGGY_BOT_HEADLESS")
# Refuse to fill a cart when the browser isn't signed in to Swiggy: a guest cart can't
# be checked out from the host's account.
SWIGGY_BOT_REQUIRE_LOGIN = env_bool("SWIGGY_BOT_REQUIRE_LOGIN", True)
# Swiggy's cart holds one restaurant. When it still has another restaurant's items,
# press "Yes, start afresh" (for the order's first restaurant only) instead of stopping.
SWIGGY_BOT_REPLACE_CART = env_bool("SWIGGY_BOT_REPLACE_CART")
# A customisable dish asks for choices (e.g. which biryani). Choose the required ones:
# the option named in the order note, else the cheapest. What it chose is shown in the
# order's steps.
SWIGGY_BOT_AUTO_OPTIONS = env_bool("SWIGGY_BOT_AUTO_OPTIONS")

# --- Swiggy catalog ------------------------------------------------------------
# Restaurants, menus and dishes come from Swiggy's public web endpoints (apps.catalog).
SWIGGY_TIMEOUT_SECONDS = float(env("SWIGGY_TIMEOUT_SECONDS", "20"))
SWIGGY_CACHE_SECONDS = int(env("SWIGGY_CACHE_SECONDS", "600"))

# --- Swiggy OAuth (a host connecting their own Swiggy account) ------------------------
# All come from Swiggy when Builders Club access is granted. Without them the Connect
# button says it isn't switched on yet. SWIGGY_TOKEN_KEY encrypts the stored tokens:
# make one with Fernet.generate_key() from the cryptography package.
SWIGGY_OAUTH_AUTHORIZE_URL = env("SWIGGY_OAUTH_AUTHORIZE_URL", "")
SWIGGY_OAUTH_TOKEN_URL = env("SWIGGY_OAUTH_TOKEN_URL", "")
SWIGGY_OAUTH_REVOKE_URL = env("SWIGGY_OAUTH_REVOKE_URL", "")
SWIGGY_OAUTH_CLIENT_ID = env("SWIGGY_OAUTH_CLIENT_ID", "")
# No secret for a public client:
SWIGGY_OAUTH_CLIENT_SECRET = env("SWIGGY_OAUTH_CLIENT_SECRET", "")
SWIGGY_OAUTH_SCOPE = env("SWIGGY_OAUTH_SCOPE", "")
# Where Swiggy sends the host back; defaults to APP_URL + /api/swiggy/callback.
SWIGGY_OAUTH_REDIRECT_URI = env("SWIGGY_OAUTH_REDIRECT_URI", "")
SWIGGY_TOKEN_KEY = env("SWIGGY_TOKEN_KEY", "")

# --- Email -------------------------------------------------------------------
EMAIL_BACKEND = env("EMAIL_BACKEND", "django.core.mail.backends.console.EmailBackend")
DEFAULT_FROM_EMAIL = env("DEFAULT_FROM_EMAIL", "lunch@localhost")
EMAIL_HOST = env("EMAIL_HOST", "localhost")
EMAIL_PORT = int(env("EMAIL_PORT", "587"))
EMAIL_HOST_USER = env("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = env("EMAIL_HOST_PASSWORD", "")
EMAIL_USE_TLS = env_bool("EMAIL_USE_TLS", True)

# --- Logging and error alerts --------------------------------------------------
# One JSON object per line, which Cloud Logging parses into structured entries.
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"json": {"()": "apps.core.logging.JsonFormatter"}},
    "handlers": {"stdout": {"class": "logging.StreamHandler", "formatter": "json"}},
    "root": {"handlers": ["stdout"], "level": env("LOG_LEVEL", "INFO")},
}

SENTRY_DSN = env("SENTRY_DSN", "")
if SENTRY_DSN:
    import sentry_sdk

    sentry_sdk.init(dsn=SENTRY_DSN, send_default_pii=False, traces_sample_rate=0.1)

# Email domains anyone can have (Gmail and the like). They never form a company: each
# person there hosts their own party instead, and others join a lunch by its link.
PUBLIC_EMAIL_DOMAINS = frozenset(
    domain.strip().lower()
    for domain in env(
        "PUBLIC_EMAIL_DOMAINS",
        "gmail.com,googlemail.com,yahoo.com,yahoo.in,ymail.com,outlook.com,"
        "hotmail.com,live.com,msn.com,icloud.com,me.com,aol.com,proton.me,"
        "protonmail.com,rediffmail.com,zoho.com,gmx.com",
    ).split(",")
    if domain.strip()
)

# Place suggestions while typing an address (OpenStreetMap data; Swiggy's own place
# search isn't reachable without its app). Photon suggests, Nominatim describes one.
PLACES_SUGGEST_URL = env("PLACES_SUGGEST_URL", "https://photon.komoot.io/api/")
PLACES_LOOKUP_URL = env(
    "PLACES_LOOKUP_URL", "https://nominatim.openstreetmap.org/lookup"
)
# Place search tries these in order: Geoapify (a free key from geoapify.com; the
# reliable one), then Photon (OpenStreetMap: free, not always up), then Open-Meteo
# (towns and areas only).
GEOAPIFY_API_KEY = env("GEOAPIFY_API_KEY", "")
GEOAPIFY_URL = env("GEOAPIFY_URL", "https://api.geoapify.com/v1/geocode/autocomplete")
PLACES_FALLBACK_URL = env(
    "PLACES_FALLBACK_URL", "https://geocoding-api.open-meteo.com/v1/search"
)
PLACES_TIMEOUT_SECONDS = float(env("PLACES_TIMEOUT_SECONDS", "4"))
PLACES_USER_AGENT = env("PLACES_USER_AGENT", "lunch-backend/1.0 (group lunch app)")
PLACES_CACHE_SECONDS = int(env("PLACES_CACHE_SECONDS", "86400"))
