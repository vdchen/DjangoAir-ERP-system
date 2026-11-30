import contextvars
import json
import logging
import re
from datetime import UTC, datetime

from django.conf import settings

from config.telemetry import get_current_trace_context

request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_CARD_RE = re.compile(r"(?<!\d)(?:\d[ -]?){13,19}(?!\d)")
_PASSPORT_RE = re.compile(
    r"(?i)\b(passport(?:_number)?|document(?:_number)?)\s*[:=]\s*['\"]?([A-Z0-9-]{4,20})['\"]?"
)


def redact_pii(text: str) -> str:
    """Scrub emails, JWT bearer tokens, payment card PANs, and passport numbers from log strings."""
    if not text:
        return text
    redacted = _JWT_RE.sub("[REDACTED_JWT]", text)
    redacted = _EMAIL_RE.sub("[REDACTED_EMAIL]", redacted)
    redacted = _CARD_RE.sub("[REDACTED_CARD]", redacted)
    redacted = _PASSPORT_RE.sub(r"\1=[REDACTED_DOC]", redacted)
    return redacted


class JsonLogFormatter(logging.Formatter):
    """Structured single-line JSON formatter with PII redaction, X-Request-ID, and OTel trace context."""

    def format(self, record: logging.LogRecord) -> str:
        trace_id, span_id = get_current_trace_context()
        payload = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "env": getattr(settings, "APP_ENV", "dev"),
            "request_id": request_id_var.get(),
            "trace_id": trace_id,
            "span_id": span_id,
            "message": redact_pii(record.getMessage()),
        }
        if record.exc_info:
            payload["exception"] = redact_pii(self.formatException(record.exc_info))
        return json.dumps(payload, default=str)
