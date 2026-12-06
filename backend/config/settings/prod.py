import logging
import os
from collections.abc import Mapping

from django.core.exceptions import ImproperlyConfigured

from .base import *  # noqa: F401, F403
from .base import LOGGING, REST_FRAMEWORK

logger = logging.getLogger("djangoair.config")

APP_ENV = "prod"
DEBUG = False

_FORBIDDEN_PLACEHOLDER_PREFIXES = ("CHANGE_ME_", "djangoair-insecure")


def _is_placeholder(value: str) -> bool:
    stripped = (value or "").strip()
    return not stripped or stripped.startswith(_FORBIDDEN_PLACEHOLDER_PREFIXES)


def validate_prod_secret_key(secret_key: str) -> None:
    if not secret_key or len(secret_key) < 32 or _is_placeholder(secret_key):
        raise ImproperlyConfigured(
            "DJANGO_SECRET_KEY must be set to a strong (>=32 char) non-default value in production."
        )


def validate_prod_settings(env: Mapping[str, str] | None = None) -> None:
    """Fail fast on insecure defaults, placeholders, or non-Stripe payment config in production."""
    source = env if env is not None else os.environ

    validate_prod_secret_key(source.get("DJANGO_SECRET_KEY", ""))

    pg_password = source.get("POSTGRES_PASSWORD", "")
    if _is_placeholder(pg_password) or pg_password == "djangoair_secret":
        raise ImproperlyConfigured(
            "POSTGRES_PASSWORD must be set to a non-default secret in production."
        )

    webhook_secret = source.get("WEBHOOK_DEFAULT_SECRET", "")
    if (
        _is_placeholder(webhook_secret)
        or webhook_secret == "djangoair-webhook-dev-secret"
        or len(webhook_secret) < 16
    ):
        raise ImproperlyConfigured(
            "WEBHOOK_DEFAULT_SECRET must be set to a strong (>=16 char) non-default secret in production."
        )

    redis_password = source.get("REDIS_PASSWORD", "")
    if _is_placeholder(redis_password) or len(redis_password) < 12:
        raise ImproperlyConfigured(
            "REDIS_PASSWORD must be set to a strong (>=12 char) non-default secret in production."
        )

    flask_secret = source.get("FLASK_SECRET_KEY", "")
    if (
        _is_placeholder(flask_secret)
        or flask_secret == "mobile-ws-dev-secret"
        or len(flask_secret) < 16
    ):
        raise ImproperlyConfigured(
            "FLASK_SECRET_KEY must be set to a strong (>=16 char) non-default secret in production."
        )

    payment_provider = source.get("PAYMENT_PROVIDER", "emulated").strip().lower()
    if payment_provider != "stripe":
        raise ImproperlyConfigured(
            "PAYMENT_PROVIDER must be 'stripe' in production (emulated payments are forbidden)."
        )

    stripe_sk = source.get("STRIPE_SECRET_KEY", "").strip()
    stripe_wh = source.get("STRIPE_WEBHOOK_SECRET", "").strip()
    stripe_pk = source.get("STRIPE_PUBLISHABLE_KEY", "").strip()
    if _is_placeholder(stripe_sk) or not stripe_sk.startswith("sk_"):
        raise ImproperlyConfigured(
            "STRIPE_SECRET_KEY must be set to a valid Stripe secret key (sk_*) in production."
        )
    if _is_placeholder(stripe_wh) or not stripe_wh.startswith("whsec_"):
        raise ImproperlyConfigured(
            "STRIPE_WEBHOOK_SECRET must be set to a valid Stripe webhook secret (whsec_*) in production."
        )
    if _is_placeholder(stripe_pk) or not stripe_pk.startswith("pk_"):
        raise ImproperlyConfigured(
            "STRIPE_PUBLISHABLE_KEY must be set to a valid Stripe publishable key (pk_*) in production."
        )

    email_backend = source.get(
        "EMAIL_BACKEND", "django.core.mail.backends.console.EmailBackend"
    ).strip()
    if "console" in email_backend.lower() or "locmem" in email_backend.lower():
        logger.warning(
            "Production is running with non-SMTP EMAIL_BACKEND=%s; outbound emails will not be delivered.",
            email_backend,
        )
    elif "smtp" in email_backend.lower():
        email_host = source.get("EMAIL_HOST", "").strip()
        if _is_placeholder(email_host) or email_host == "mailpit":
            raise ImproperlyConfigured(
                "EMAIL_HOST must be configured to a real SMTP server in production."
            )

    for optional_var in ("GOOGLE_OAUTH_CLIENT_ID", "SENTRY_DSN", "OPENAI_API_KEY", "GEMINI_API_KEY"):
        val = source.get(optional_var, "").strip()
        if val.startswith(_FORBIDDEN_PLACEHOLDER_PREFIXES):
            raise ImproperlyConfigured(
                f"{optional_var} contains an unconfigured placeholder value in production."
            )

    copilot_provider = source.get("AI_COPILOT_PROVIDER", "deterministic").strip().lower()
    if copilot_provider == "openai" and _is_placeholder(source.get("OPENAI_API_KEY", "")):
        raise ImproperlyConfigured(
            "OPENAI_API_KEY is required when AI_COPILOT_PROVIDER=openai in production."
        )
    if copilot_provider == "gemini" and _is_placeholder(source.get("GEMINI_API_KEY", "")):
        raise ImproperlyConfigured(
            "GEMINI_API_KEY is required when AI_COPILOT_PROVIDER=gemini in production."
        )


if os.environ.get("DJANGO_SETTINGS_MODULE") == "config.settings.prod":
    validate_prod_settings(os.environ)

# Production Redis cache (dedicated LRU instance)
CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.redis.RedisCache",
        "LOCATION": os.environ.get("REDIS_CACHE_URL", "redis://redis_cache:6379/0"),
    }
}

# Strict transport and cookie security behind TLS-terminating Nginx/Ingress
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
SECURE_SSL_REDIRECT = os.environ.get("SECURE_SSL_REDIRECT", "1") == "1"
SECURE_REDIRECT_EXEMPT = [r"^api/v1/health/", r"^api/v1/metrics/$"]
SECURE_HSTS_SECONDS = int(os.environ.get("SECURE_HSTS_SECONDS", "31536000"))
SECURE_HSTS_INCLUDE_SUBDOMAINS = True
SECURE_HSTS_PRELOAD = True
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = "strict-origin-when-cross-origin"
SESSION_COOKIE_SECURE = os.environ.get("SECURE_COOKIES", "1") == "1"
CSRF_COOKIE_SECURE = os.environ.get("SECURE_COOKIES", "1") == "1"
X_FRAME_OPTIONS = "DENY"
GOOGLE_OAUTH_DEV_MOCK_ENABLED = False
WEBHOOK_ALLOW_PRIVATE_URLS = False
ROLLING_FLIGHT_SCHEDULE_ENABLED = os.environ.get("ROLLING_FLIGHT_SCHEDULE_ENABLED", "0") == "1"
OUTBOX_REQUIRE_REDIS_PUBSUB = os.environ.get("OUTBOX_REQUIRE_REDIS_PUBSUB", "1") == "1"
API_DOCS_REQUIRE_ADMIN = True
FRONTEND_BASE_URL = os.environ.get(
    "FRONTEND_BASE_URL",
    f"https://{os.environ.get('DOMAIN_NAME', 'localhost')}",
).rstrip("/")
LOGGING["handlers"]["console"]["formatter"] = "json"
REST_FRAMEWORK = {
    **REST_FRAMEWORK,
    "DEFAULT_THROTTLE_RATES": {
        "anon": os.environ.get("THROTTLE_RATE_ANON", "60/min"),
        "user": os.environ.get("THROTTLE_RATE_USER", "180/min"),
        "auth": os.environ.get("THROTTLE_RATE_AUTH", "15/min"),
        "booking": os.environ.get("THROTTLE_RATE_BOOKING", "30/min"),
        "booking_lookup": os.environ.get("THROTTLE_RATE_BOOKING_LOOKUP", "30/min"),
        "seat_hold": os.environ.get("THROTTLE_RATE_SEAT_HOLD", "15/min"),
        "copilot": os.environ.get("THROTTLE_RATE_COPILOT", "20/min"),
        "privacy": os.environ.get("THROTTLE_RATE_PRIVACY", "10/min"),
    },
}
