import os

from .base import *  # noqa: F401, F403
from .base import LOGGING, REST_FRAMEWORK

APP_ENV = "prod"
DEBUG = False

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
LOGGING["handlers"]["console"]["formatter"] = "json"
REST_FRAMEWORK = {
    **REST_FRAMEWORK,
    "DEFAULT_THROTTLE_RATES": {
        "auth": os.environ.get("THROTTLE_RATE_AUTH", "15/min"),
        "booking": os.environ.get("THROTTLE_RATE_BOOKING", "30/min"),
        "copilot": os.environ.get("THROTTLE_RATE_COPILOT", "20/min"),
        "privacy": os.environ.get("THROTTLE_RATE_PRIVACY", "10/min"),
    },
}
