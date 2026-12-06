import hashlib
import hmac
import os
from collections.abc import Mapping
from datetime import UTC, datetime
from threading import Lock

import jwt
from flask import Flask, jsonify, render_template, request

APP_ENV = os.environ.get("APP_ENV", "dev")
WEBHOOK_SECRET = os.environ.get("WEBHOOK_DEFAULT_SECRET", "djangoair-webhook-dev-secret")
MAX_STORED_EVENTS = 100

_FORBIDDEN_PREFIXES = ("CHANGE_ME_", "djangoair-insecure")
_STAFF_ROLES = frozenset({"GATE_MANAGER", "CHECKIN_MANAGER", "SUPERVISOR"})
_PII_SENSITIVE_KEYS = frozenset(
    {
        "document_number",
        "passport_number",
        "date_of_birth",
        "contact_email",
        "email",
        "password",
        "temp_password",
        "access_token",
        "card_number",
        "cvv",
        "secret",
        "passenger",
        "passenger_name",
        "first_name",
        "last_name",
        "full_name",
        "staff",
        "staff_email",
    }
)


def _is_placeholder(value: str) -> bool:
    stripped = (value or "").strip()
    return not stripped or stripped.startswith(_FORBIDDEN_PREFIXES)


def validate_runtime_config(env: Mapping[str, str] | None = None) -> None:
    """Fail fast in production when webhook signing or JWT secrets are default/missing."""
    source = env if env is not None else os.environ
    current_env = (source.get("APP_ENV") or APP_ENV).strip().lower()
    if current_env not in {"prod", "staging"}:
        return

    secret = source.get("WEBHOOK_DEFAULT_SECRET", "")
    if _is_placeholder(secret) or secret == "djangoair-webhook-dev-secret" or len(secret) < 16:
        raise RuntimeError(
            "WEBHOOK_DEFAULT_SECRET must be set to a strong (>=16 char) non-default value in production."
        )

    django_secret = source.get("DJANGO_SECRET_KEY", "")
    if _is_placeholder(django_secret) or len(django_secret) < 32:
        raise RuntimeError(
            "DJANGO_SECRET_KEY must be set to a strong (>=32 char) non-default value in production."
        )


validate_runtime_config()

app = Flask(__name__, static_url_path="/mock-webhook/static")
app.config["MAX_CONTENT_LENGTH"] = 256 * 1024

_events_lock = Lock()
received_events: list[dict] = []


def _current_env() -> str:
    return (os.environ.get("APP_ENV") or APP_ENV).strip().lower()


def _get_django_secret() -> str:
    return os.environ.get("DJANGO_SECRET_KEY", "djangoair-insecure-dev-secret-key-min-32-bytes")


def _get_webhook_secret() -> str:
    return os.environ.get("WEBHOOK_DEFAULT_SECRET", WEBHOOK_SECRET)


def verify_signature(secret: str, raw_body: bytes, signature_header: str) -> bool:
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header)


def verify_staff_request() -> tuple[bool, int, str]:
    """Authorize production GET/DELETE via staff Django JWT or X-Webhook-Admin-Secret."""
    admin_secret = request.headers.get("X-Webhook-Admin-Secret", "").strip()
    expected_secret = _get_webhook_secret()
    if admin_secret and expected_secret and hmac.compare_digest(admin_secret, expected_secret):
        return True, 200, ""

    auth_header = (request.headers.get("Authorization") or "").strip()
    if not auth_header:
        return False, 401, "Staff JWT or X-Webhook-Admin-Secret required in production."

    token = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else auth_header
    try:
        claims = jwt.decode(
            token,
            _get_django_secret(),
            algorithms=["HS256"],
            options={"require": ["exp"]},
        )
    except jwt.PyJWTError:
        return False, 401, "Invalid or expired Bearer JWT."

    if claims.get("token_type", "access") != "access":
        return False, 401, "Access token required."

    if claims.get("is_superuser") or claims.get("role") in _STAFF_ROLES:
        return True, 200, ""

    return False, 403, "Staff privileges required to inspect or clear webhook deliveries."


def redact_pii(obj):
    """Recursively redact sensitive PII/credential fields before storing or serving webhook payloads."""
    if isinstance(obj, dict):
        cleaned = {}
        for key, value in obj.items():
            if str(key).lower() in _PII_SENSITIVE_KEYS:
                cleaned[key] = "[REDACTED]"
            else:
                cleaned[key] = redact_pii(value)
        return cleaned
    if isinstance(obj, list):
        return [redact_pii(item) for item in obj]
    return obj


@app.route("/mock-webhook/")
@app.route("/")
def index():
    return render_template("index.html", app_env=_current_env())


@app.route("/mock-webhook/health")
@app.route("/health")
def health():
    with _events_lock:
        count = len(received_events)
    return jsonify({"status": "ok", "service": "webhook_mock", "received_count": count})


@app.route("/mock-webhook/events", methods=["GET", "POST", "DELETE"])
def webhook_events():
    hardened = _current_env() in ("prod", "staging")

    if request.method in ("GET", "DELETE"):
        if hardened:
            ok, code, err = verify_staff_request()
            if not ok:
                return jsonify({"error": err}), code

        if request.method == "GET":
            with _events_lock:
                return jsonify({"count": len(received_events), "events": list(received_events)})

        with _events_lock:
            received_events.clear()
        return jsonify({"cleared": True}), 200

    raw_body = request.get_data()
    sig_header = request.headers.get("X-DjangoAir-Signature", "")
    ts_header = request.headers.get("X-DjangoAir-Timestamp", "").strip()
    sig_v2_header = request.headers.get("X-DjangoAir-Signature-V2", "").strip()
    secret = _get_webhook_secret()

    if not ts_header or not sig_v2_header:
        return jsonify(
            {"error": "Missing required X-DjangoAir-Timestamp or X-DjangoAir-Signature-V2 header"}
        ), 401

    try:
        req_ts = int(ts_header)
    except ValueError:
        return jsonify({"error": "Malformed X-DjangoAir-Timestamp header"}), 401

    if abs(int(datetime.now(UTC).timestamp()) - req_ts) > 300:
        return jsonify({"error": "Webhook timestamp outside 300s replay window"}), 401

    signed_payload = f"{ts_header}.".encode() + raw_body
    if not verify_signature(secret, signed_payload, sig_v2_header):
        return jsonify({"error": "Invalid HMAC-V2 timestamped signature"}), 401

    if sig_header and not verify_signature(secret, raw_body, sig_header):
        return jsonify({"error": "Invalid HMAC signature"}), 401

    payload = request.get_json(silent=True) or {}
    sanitized_payload = redact_pii(payload)
    record = {
        "received_at": datetime.now(UTC).isoformat(),
        "event": request.headers.get("X-DjangoAir-Event", payload.get("event", "unknown")),
        "signature_verified": True,
        "payload": sanitized_payload,
    }
    with _events_lock:
        received_events.insert(0, record)
        del received_events[MAX_STORED_EVENTS:]

    return jsonify({"received": True, "event": record["event"]}), 200


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5002)
