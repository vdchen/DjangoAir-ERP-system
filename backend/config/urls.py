import threading

import redis
from django.conf import settings
from django.contrib import admin
from django.db import connection
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse
from django.urls import include, path
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerSplitView
from rest_framework.authentication import SessionAuthentication
from rest_framework.permissions import AllowAny, IsAdminUser
from rest_framework_simplejwt.authentication import JWTAuthentication

from apps.integrations.metrics import metrics_view

_REDIS_POOL_LOCK = threading.Lock()
_REDIS_POOLS: dict[str, redis.ConnectionPool] = {}


def _get_health_redis_pool(url: str) -> redis.ConnectionPool:
    with _REDIS_POOL_LOCK:
        pool = _REDIS_POOLS.get(url)
        if pool is None:
            pool = redis.ConnectionPool.from_url(
                url,
                max_connections=4,
                socket_connect_timeout=1,
                socket_timeout=1,
            )
            _REDIS_POOLS[url] = pool
        return pool


def _check_database() -> bool:
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
        return True
    except Exception:
        return False


def _check_redis() -> bool:
    try:
        pool = _get_health_redis_pool(settings.REDIS_URL)
        client = redis.Redis(connection_pool=pool)
        return bool(client.ping())
    except Exception:
        return False


def health_live(_request: HttpRequest) -> HttpResponse:
    """Kubernetes-style liveness probe: confirms the Django process is alive."""
    return JsonResponse({"status": "alive", "env": settings.APP_ENV}, status=200)


def health_ready(_request: HttpRequest) -> HttpResponse:
    """Kubernetes-style readiness probe: verifies PostgreSQL and Redis connectivity."""
    db_ok = _check_database()
    redis_ok = _check_redis()
    all_ok = db_ok and redis_ok
    return JsonResponse(
        {
            "status": "ok" if all_ok else "degraded",
            "env": settings.APP_ENV,
            "database": db_ok,
            "redis": redis_ok,
        },
        status=200 if all_ok else 503,
    )


def health_check(_request: HttpRequest) -> HttpResponse:
    """Backward-compatible health endpoint verifying database connectivity."""
    db_ok = _check_database()
    return JsonResponse(
        {"status": "ok" if db_ok else "degraded", "env": settings.APP_ENV, "database": db_ok},
        status=200 if db_ok else 503,
    )


class _ApiDocsAccessMixin:
    """Gate OpenAPI schema & Swagger UI via ENABLE_API_DOCS and admin auth in production."""

    def initial(self, request, *args, **kwargs):
        if not getattr(settings, "ENABLE_API_DOCS", True):
            raise Http404("API documentation is disabled in this environment.")
        return super().initial(request, *args, **kwargs)  # type: ignore[misc]

    def get_authenticators(self):
        if getattr(settings, "API_DOCS_REQUIRE_ADMIN", False):
            return [JWTAuthentication(), SessionAuthentication()]
        return super().get_authenticators()  # type: ignore[misc]

    def get_permissions(self):
        if getattr(settings, "API_DOCS_REQUIRE_ADMIN", False):
            return [IsAdminUser()]
        return [AllowAny()]


class GatedSpectacularAPIView(_ApiDocsAccessMixin, SpectacularAPIView):
    pass


class GatedSpectacularSwaggerSplitView(_ApiDocsAccessMixin, SpectacularSwaggerSplitView):
    """CSP-safe Swagger UI separating HTML and bootstrap JS (zero 'unsafe-inline' scripts)."""

    url_name = "schema"


urlpatterns = [
    path("admin/", admin.site.urls),
    path("metrics", metrics_view, name="prometheus-metrics-root"),
    path("api/v1/metrics/", metrics_view, name="prometheus-metrics"),
    path("api/v1/health/", health_check, name="health-check"),
    path("api/v1/health/live/", health_live, name="health-live"),
    path("api/v1/health/ready/", health_ready, name="health-ready"),
    path("api/v1/schema/", GatedSpectacularAPIView.as_view(), name="schema"),
    path("api/v1/docs/", GatedSpectacularSwaggerSplitView.as_view(), name="swagger-ui"),
    path("api/v1/", include("apps.accounts.urls")),
    path("api/v1/", include("apps.fleet.urls")),
    path("api/v1/", include("apps.flights.urls")),
    path("api/v1/", include("apps.bookings.urls")),
    path("api/v1/", include("apps.payments.urls")),
    path("api/v1/", include("apps.integrations.urls")),
    path("api/v1/", include("apps.copilot.urls")),
    path("api/v1/", include("apps.privacy.urls")),
    path("api/v1/", include("apps.crew.urls")),
    path("api/v1/", include("apps.maintenance.urls")),
    path("api/v1/", include("apps.loyalty.urls")),
]
