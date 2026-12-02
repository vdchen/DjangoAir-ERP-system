import contextvars
import json
import logging
import re
from datetime import UTC, datetime
from typing import Any

from django.conf import settings

from config.telemetry import get_current_trace_context

request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_CARD_RE = re.compile(r"(?<!\d)(?:\d[ -]?){13,19}(?!\d)")
_PASSPORT_RE = re.compile(
    r"(?i)(['\"]?)(passport(?:_number)?|document(?:_number)?)\1\s*[:=]\s*(['\"]?)([A-Z0-9-]{4,24})\3"
)
_QUERY_SECRET_RE = re.compile(
    r"(?i)([?&](?:id_token|key|api_key|apikey|access_token|refresh_token|token|secret)=)([^&\s'\"]+)"
)
_KV_SECRET_RE = re.compile(
    r"(?i)(['\"]?)(password|generated_password|passwd|cvv|cvc|card_number|stripe_secret_key|api_key|secret_key|webhook_secret|id_token|refresh_token)\1\s*[:=]\s*(['\"]?)([^'\",\s}\]]+)\3"
)
_STRIPE_KEY_RE = re.compile(r"\b(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{10,}\b")
_GOOGLE_API_KEY_RE = re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b")

SENSITIVE_FIELD_NAMES = frozenset(
    {
        "password",
        "new_password",
        "old_password",
        "generated_password",
        "passwd",
        "secret",
        "secret_key",
        "api_key",
        "apikey",
        "authorization",
        "cookie",
        "cookies",
        "set-cookie",
        "id_token",
        "access_token",
        "refresh_token",
        "token",
        "card_number",
        "pan",
        "cvv",
        "cvc",
        "passport",
        "passport_number",
        "document_number",
        "date_of_birth",
        "dob",
        "stripe_secret_key",
        "stripe_webhook_secret",
        "gemini_api_key",
        "openai_api_key",
    }
)


def redact_pii(text: str) -> str:
    """Scrub emails, JWTs, card PANs, passport/document IDs, and API/query secrets from log strings."""
    if not text:
        return text
    redacted = _JWT_RE.sub("[REDACTED_JWT]", text)
    redacted = _STRIPE_KEY_RE.sub("[REDACTED_SECRET]", redacted)
    redacted = _GOOGLE_API_KEY_RE.sub("[REDACTED_SECRET]", redacted)
    redacted = _QUERY_SECRET_RE.sub(r"\1[REDACTED_SECRET]", redacted)
    redacted = _EMAIL_RE.sub("[REDACTED_EMAIL]", redacted)
    redacted = _CARD_RE.sub("[REDACTED_CARD]", redacted)
    redacted = _PASSPORT_RE.sub(r"\1\2\1=[REDACTED_DOC]", redacted)
    redacted = _KV_SECRET_RE.sub(r"\1\2\1=[REDACTED_SECRET]", redacted)
    return redacted


def scrub_sensitive_structure(value: Any, *, _depth: int = 0) -> Any:
    """Recursively scrub sensitive dictionary keys and PII strings across nested payloads."""
    if _depth > 12:
        return "[REDACTED_MAX_DEPTH]"
    if isinstance(value, str):
        return redact_pii(value)
    if isinstance(value, dict):
        cleaned: dict[Any, Any] = {}
        for k, v in value.items():
            key_lower = str(k).strip().lower()
            if key_lower in SENSITIVE_FIELD_NAMES or any(
                marker in key_lower
                for marker in ("password", "secret", "cvv", "cvc", "card_number", "passport", "document_number")
            ):
                cleaned[k] = "[REDACTED]"
            else:
                cleaned[k] = scrub_sensitive_structure(v, _depth=_depth + 1)
        return cleaned
    if isinstance(value, list):
        return [scrub_sensitive_structure(item, _depth=_depth + 1) for item in value]
    if isinstance(value, tuple):
        return tuple(scrub_sensitive_structure(item, _depth=_depth + 1) for item in value)
    return value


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
