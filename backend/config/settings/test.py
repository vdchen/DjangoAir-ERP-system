import os

from .base import *  # noqa: F401, F403
from .base import REST_FRAMEWORK

APP_ENV = "test"
DEBUG = False
WHITENOISE_USE_FINDERS = True
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
CELERY_TASK_ALWAYS_EAGER = os.environ.get("CELERY_TASK_ALWAYS_EAGER", "1") == "1"
CELERY_TASK_EAGER_PROPAGATES = True
CELERY_TASK_IGNORE_RESULT = False
GOOGLE_OAUTH_DEV_MOCK_ENABLED = True
WEBHOOK_ALLOW_PRIVATE_URLS = True
API_DOCS_REQUIRE_ADMIN = False
REST_FRAMEWORK = {
    **REST_FRAMEWORK,
    "DEFAULT_THROTTLE_RATES": {
        "anon": "10000/min",
        "user": "10000/min",
        "auth": "10000/min",
        "booking": "10000/min",
        "booking_lookup": "10000/min",
        "seat_hold": "10000/min",
        "copilot": "10000/min",
        "privacy": "10000/min",
    },
}

# Use real Redis cache in test runs whenever REDIS_CACHE_URL / USE_REDIS_FOR_TESTS is enabled
if os.environ.get("USE_REDIS_FOR_TESTS", "0") == "1" or os.environ.get("REDIS_CACHE_URL"):
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": os.environ.get(
                "REDIS_CACHE_URL",
                os.environ.get("REDIS_URL", "redis://redis:6379/2"),
            ),
        }
    }

# Allow running tests natively with SQLite if PostgreSQL is not specified
if os.environ.get("USE_SQLITE_FOR_TESTS", "0") == "1":
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": ":memory:",
        }
    }
