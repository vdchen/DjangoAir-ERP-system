import os

from django.http import HttpResponse
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Histogram,
    generate_latest,
    multiprocess,
)

HTTP_REQUESTS_TOTAL = Counter(
    "djangoair_http_requests_total",
    "Total HTTP requests handled by DjangoAir API",
    ["method", "endpoint", "status"],
)

HTTP_REQUEST_DURATION_SECONDS = Histogram(
    "djangoair_http_request_duration_seconds",
    "HTTP request latency in seconds",
    ["method", "endpoint"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0),
)

BOOKINGS_CREATED_TOTAL = Counter(
    "djangoair_bookings_created_total",
    "Total flight bookings created",
)

BOOKINGS_EXPIRED_TOTAL = Counter(
    "djangoair_bookings_expired_total",
    "Total unpaid RESERVED bookings auto-expired by Celery Beat",
)

PAYMENTS_TOTAL = Counter(
    "djangoair_payments_total",
    "Total payment attempts by provider and status",
    ["provider", "status"],
)

OUTBOX_EVENTS_TOTAL = Counter(
    "djangoair_outbox_events_total",
    "Transactional outbox events by event type and final status",
    ["event_type", "status"],
)

COPILOT_REQUESTS_TOTAL = Counter(
    "djangoair_copilot_requests_total",
    "AI Copilot assist requests by provider, intent, and grounding pass state",
    ["provider", "intent", "grounding_passed"],
)

LOYALTY_MILES_TOTAL = Counter(
    "djangoair_loyalty_miles_total",
    "Loyalty miles accrued or redeemed by transaction type",
    ["tx_type"],
)

GDPR_REQUESTS_TOTAL = Counter(
    "djangoair_gdpr_requests_total",
    "Completed GDPR data subject requests by type",
    ["request_type"],
)


def metrics_view(_request):
    """Expose Prometheus metrics across Gunicorn/Celery workers in exposition format."""
    if os.environ.get("PROMETHEUS_MULTIPROC_DIR"):
        registry = CollectorRegistry()
        multiprocess.MultiProcessCollector(registry)
        payload = generate_latest(registry)
    else:
        payload = generate_latest()
    return HttpResponse(payload, content_type=CONTENT_TYPE_LATEST)
