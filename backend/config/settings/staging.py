import os

from django.core.exceptions import ImproperlyConfigured

from .base import *  # noqa: F401, F403
from .base import LOGGING, SECRET_KEY

APP_ENV = "staging"
DEBUG = False

if os.environ.get("DJANGO_SETTINGS_MODULE") == "config.settings.staging" and (
    not SECRET_KEY
    or len(SECRET_KEY) < 32
    or SECRET_KEY.startswith(("djangoair-insecure", "CHANGE_ME_"))
):
    raise ImproperlyConfigured(
        "DJANGO_SECRET_KEY must be set to a strong (>=32 char) non-default value in staging."
    )

# Redis-backed cache matching production topology
CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.redis.RedisCache",
        "LOCATION": os.environ.get("REDIS_CACHE_URL", "redis://redis:6379/2"),
    }
}

# Production-like security headers behind Nginx TLS proxy
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
SECURE_SSL_REDIRECT = os.environ.get("SECURE_SSL_REDIRECT", "1") == "1"
SECURE_REDIRECT_EXEMPT = [r"^api/v1/health/", r"^api/v1/metrics/$"]
SECURE_HSTS_SECONDS = int(os.environ.get("SECURE_HSTS_SECONDS", "3600"))
SECURE_HSTS_INCLUDE_SUBDOMAINS = True
SECURE_CONTENT_TYPE_NOSNIFF = True
SESSION_COOKIE_SECURE = os.environ.get("SECURE_COOKIES", "1") == "1"
CSRF_COOKIE_SECURE = os.environ.get("SECURE_COOKIES", "1") == "1"
X_FRAME_OPTIONS = "DENY"
GOOGLE_OAUTH_DEV_MOCK_ENABLED = False
WEBHOOK_ALLOW_PRIVATE_URLS = False
API_DOCS_REQUIRE_ADMIN = os.environ.get("API_DOCS_REQUIRE_ADMIN", "1") == "1"
LOGGING["handlers"]["console"]["formatter"] = "json"
