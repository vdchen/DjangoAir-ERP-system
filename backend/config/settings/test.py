import os

from .base import *  # noqa: F401, F403
from .base import REST_FRAMEWORK

APP_ENV = "test"
DEBUG = False
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
CELERY_TASK_ALWAYS_EAGER = True
CELERY_TASK_EAGER_PROPAGATES = True
GOOGLE_OAUTH_DEV_MOCK_ENABLED = True
REST_FRAMEWORK = {
    **REST_FRAMEWORK,
    "DEFAULT_THROTTLE_RATES": {
        "auth": "10000/min",
        "booking": "10000/min",
        "copilot": "10000/min",
        "privacy": "10000/min",
    },
}

# Allow running tests natively with SQLite if PostgreSQL is not specified
if os.environ.get("USE_SQLITE_FOR_TESTS", "0") == "1":
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": ":memory:",
        }
    }
