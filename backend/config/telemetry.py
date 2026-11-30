import logging
import os
from typing import Any

from opentelemetry import trace
from opentelemetry.sdk.resources import SERVICE_NAME, Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

logger = logging.getLogger("djangoair.telemetry")

_CONFIGURED = False
_SENTRY_CONFIGURED = False


def scrub_sentry_event(event: Any, _hint: dict[str, Any] | None = None) -> Any:
    """Apply GDPR PII redaction to Sentry exception & message payloads before transmission."""
    from apps.integrations.logging_utils import redact_pii

    if isinstance(event.get("message"), str):
        event["message"] = redact_pii(event["message"])

    logentry = event.get("logentry")
    if isinstance(logentry, dict) and isinstance(logentry.get("formatted"), str):
        logentry["formatted"] = redact_pii(logentry["formatted"])

    exc_block = event.get("exception")
    if isinstance(exc_block, dict):
        for val in exc_block.get("values") or []:
            if isinstance(val, dict) and isinstance(val.get("value"), str):
                val["value"] = redact_pii(val["value"])

    event.pop("user", None)
    return event


def configure_sentry(*, service_name: str = "djangoair-backend", force: bool = False) -> bool:
    """Conditionally initialize Sentry Django + Celery error tracking when SENTRY_DSN is set."""
    global _SENTRY_CONFIGURED
    if _SENTRY_CONFIGURED and not force:
        return True

    dsn = os.environ.get("SENTRY_DSN", "").strip()
    if not dsn:
        return False

    import sentry_sdk
    from sentry_sdk.integrations.celery import CeleryIntegration
    from sentry_sdk.integrations.django import DjangoIntegration

    app_env = os.environ.get("APP_ENV", "dev")
    try:
        traces_rate = float(os.environ.get("SENTRY_TRACES_SAMPLE_RATE", "0.1"))
    except ValueError:
        traces_rate = 0.1

    sentry_sdk.init(
        dsn=dsn,
        environment=app_env,
        release=os.environ.get("APP_RELEASE", f"{service_name}@1.2.0"),
        integrations=[DjangoIntegration(), CeleryIntegration()],
        traces_sample_rate=max(0.0, min(traces_rate, 1.0)),
        send_default_pii=False,
        before_send=scrub_sentry_event,
    )
    logger.info("Sentry error tracking configured for %s (env=%s)", service_name, app_env)
    _SENTRY_CONFIGURED = True
    return True


def configure_telemetry(
    service_name: str | None = None,
    *,
    instrument_django: bool = False,
    instrument_celery: bool = False,
    force: bool = False,
) -> bool:
    """Configure OpenTelemetry OTLP HTTP tracing when enabled via environment variables.

    Safe to call in all environments: if neither OTEL_TRACES_ENABLED=1 nor
    OTEL_EXPORTER_OTLP_ENDPOINT is set (and force=False), this is a clean no-op.
    """
    global _CONFIGURED
    if _CONFIGURED and not force:
        return True

    endpoint = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
    enabled = os.environ.get("OTEL_TRACES_ENABLED", "0") == "1" or bool(endpoint)
    if not enabled and not force:
        return False

    svc = service_name or os.environ.get("OTEL_SERVICE_NAME", "djangoair-backend")
    app_env = os.environ.get("APP_ENV", "dev")
    resource = Resource.create(
        {
            SERVICE_NAME: svc,
            "deployment.environment": app_env,
        }
    )
    provider = TracerProvider(resource=resource)

    if endpoint:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        traces_endpoint = endpoint if endpoint.endswith("/v1/traces") else f"{endpoint.rstrip('/')}/v1/traces"
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=traces_endpoint)))
        logger.info("OpenTelemetry OTLP exporter configured for %s -> %s", svc, traces_endpoint)
    else:
        logger.info("OpenTelemetry in-process TracerProvider configured for %s", svc)

    trace.set_tracer_provider(provider)

    from opentelemetry.instrumentation.requests import RequestsInstrumentor

    if not RequestsInstrumentor().is_instrumented_by_opentelemetry:
        RequestsInstrumentor().instrument()

    if instrument_django:
        from opentelemetry.instrumentation.django import DjangoInstrumentor

        if not DjangoInstrumentor().is_instrumented_by_opentelemetry:
            DjangoInstrumentor().instrument()

    if instrument_celery:
        from opentelemetry.instrumentation.celery import CeleryInstrumentor

        if not CeleryInstrumentor().is_instrumented_by_opentelemetry:
            CeleryInstrumentor().instrument()

    _CONFIGURED = True
    return True


def get_current_trace_context() -> tuple[str, str]:
    """Return (trace_id_hex, span_id_hex) for the active OpenTelemetry span, or ('-', '-')."""
    span = trace.get_current_span()
    ctx = span.get_span_context() if span else None
    if ctx and ctx.is_valid:
        return f"{ctx.trace_id:032x}", f"{ctx.span_id:016x}"
    return "-", "-"
