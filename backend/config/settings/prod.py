import os

from django.core.exceptions import ImproperlyConfigured

from .base import *  # noqa: F401, F403
from .base import LOGGING, SECRET_KEY

APP_ENV = "prod"
DEBUG = False


def validate_prod_secret_key(secret_key: str) -> None:
    if (
        not secret_key
        or len(secret_key) < 32
        or secret_key.startswith(("djangoair-insecure", "CHANGE_ME_"))
    ):
        raise ImproperlyConfigured(
            "DJANGO_SECRET_KEY must be set to a strong (>=32 char) non-default value in production."
        )


if os.environ.get("DJANGO_SETTINGS_MODULE") == "config.settings.prod":
    validate_prod_secret_key(SECRET_KEY)

# Production Redis cache
CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.redis.RedisCache",
        "LOCATION": os.environ.get("REDIS_CACHE_URL", "redis://redis:6379/2"),
    }
}

# Strict transport and cookie security behind TLS-terminating Nginx/Ingress
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
SECURE_SSL_REDIRECT = os.environ.get("SECURE_SSL_REDIRECT", "1") == "1"
SECURE_HSTS_SECONDS = int(os.environ.get("SECURE_HSTS_SECONDS", "31536000"))
SECURE_HSTS_INCLUDE_SUBDOMAINS = True
SECURE_HSTS_PRELOAD = True
SECURE_CONTENT_TYPE_NOSNIFF = True
SESSION_COOKIE_SECURE = os.environ.get("SECURE_COOKIES", "1") == "1"
CSRF_COOKIE_SECURE = os.environ.get("SECURE_COOKIES", "1") == "1"
X_FRAME_OPTIONS = "DENY"
GOOGLE_OAUTH_DEV_MOCK_ENABLED = False
LOGGING["handlers"]["console"]["formatter"] = "json"
