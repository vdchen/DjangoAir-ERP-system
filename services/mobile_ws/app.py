import json
import logging
import os
import threading
import time
from collections.abc import Mapping

ASYNC_MODE = os.environ.get("SOCKETIO_ASYNC_MODE", "gevent")
if ASYNC_MODE == "gevent":
    from gevent import monkey

    monkey.patch_all()

import jwt  # noqa: E402
import redis  # noqa: E402
from flask import Flask, jsonify, render_template, request  # noqa: E402
from flask_socketio import SocketIO, emit, join_room, leave_room  # noqa: E402

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("mobile_ws")

APP_ENV = os.environ.get("APP_ENV", "dev")
REDIS_URL = os.environ.get("REDIS_URL", "redis://redis:6379/0")
REDIS_EVENTS_CHANNEL = os.environ.get("REDIS_EVENTS_CHANNEL", "djangoair:events")
_raw_cors = os.environ.get("CORS_ALLOWED_ORIGINS", "").strip()
CORS_ORIGINS = (
    [o.strip() for o in _raw_cors.split(",") if o.strip()]
    if _raw_cors
    else ("*" if APP_ENV not in ("prod", "staging") else [])
)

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
_PUBLIC_FLIGHT_KEYS = frozenset({"flight_number", "status", "gate", "departure_time", "arrival_time"})
MAX_ROOMS_PER_CLIENT = 20


def _is_placeholder(value: str) -> bool:
    stripped = (value or "").strip()
    return not stripped or stripped.startswith(_FORBIDDEN_PREFIXES)


def validate_runtime_config(env: Mapping[str, str] | None = None) -> None:
    """Fail fast in production if Flask or Django JWT signing secrets are missing/default."""
    source = env if env is not None else os.environ
    current_env = (source.get("APP_ENV") or APP_ENV).strip().lower()
    if current_env not in {"prod", "staging"}:
        return

    flask_secret = source.get("FLASK_SECRET_KEY", "")
    if _is_placeholder(flask_secret) or flask_secret == "mobile-ws-dev-secret" or len(flask_secret) < 16:
        raise RuntimeError(
            "FLASK_SECRET_KEY must be set to a strong (>=16 char) non-default value in production."
        )

    django_secret = source.get("DJANGO_SECRET_KEY", "")
    if _is_placeholder(django_secret) or len(django_secret) < 32:
        raise RuntimeError(
            "DJANGO_SECRET_KEY must be set to a strong (>=32 char) non-default value in production."
        )


validate_runtime_config()

app = Flask(__name__, static_url_path="/mobile-mock/static")
app.config["SECRET_KEY"] = os.environ.get("FLASK_SECRET_KEY", "mobile-ws-dev-secret")
app.config["MAX_CONTENT_LENGTH"] = 256 * 1024
_message_queue = REDIS_URL if ASYNC_MODE != "threading" else None
socketio = SocketIO(
    app,
    cors_allowed_origins=CORS_ORIGINS,
    async_mode=ASYNC_MODE,
    manage_session=False,
    message_queue=_message_queue,
)

recent_events: list[dict] = []
MAX_EVENTS = 50
_events_lock = threading.Lock()
_sid_claims: dict[str, dict] = {}
_sid_rooms: dict[str, set[str]] = {}


def _current_env() -> str:
    return (os.environ.get("APP_ENV") or APP_ENV).strip().lower()


def _get_django_secret() -> str:
    return os.environ.get("DJANGO_SECRET_KEY", "djangoair-insecure-dev-secret-key-min-32-bytes")


def verify_access_token(raw_token: str | None) -> dict | None:
    """Verify a Django SimpleJWT HS256 access token and return decoded claims or None."""
    token = (raw_token or "").strip()
    if not token:
        return None
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    try:
        claims = jwt.decode(
            token,
            _get_django_secret(),
            algorithms=["HS256"],
            options={"require": ["exp"]},
        )
    except jwt.PyJWTError:
        return None
    if claims.get("token_type", "access") != "access":
        return None
    return claims


def is_supervisor_claims(claims: dict | None) -> bool:
    return bool(claims and (claims.get("is_superuser") or claims.get("role") == "SUPERVISOR"))


def is_staff_claims(claims: dict | None) -> bool:
    return bool(claims and (claims.get("is_superuser") or claims.get("role") in _STAFF_ROLES))


def redact_pii(obj):
    """Recursively redact sensitive passenger/staff PII keys from event payloads."""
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


def _public_flight_envelope(envelope: dict) -> dict:
    """Strip passenger/booking details from public flight-status room broadcasts (C-3)."""
    data = envelope.get("data", {}) if isinstance(envelope, dict) else {}
    safe_data = {
        key: data[key]
        for key in _PUBLIC_FLIGHT_KEYS
        if isinstance(data, dict) and key in data
    }
    return {
        "event": envelope.get("event", "flight.update") if isinstance(envelope, dict) else "flight.update",
        "timestamp": envelope.get("timestamp") if isinstance(envelope, dict) else None,
        "data": safe_data,
    }


def broadcast_domain_event(envelope: dict) -> None:
    """Broadcast a sanitized domain event envelope to privileged and scoped rooms."""
    if not isinstance(envelope, dict):
        return

    sanitized = redact_pii(envelope)
    with _events_lock:
        recent_events.insert(0, sanitized)
        del recent_events[MAX_EVENTS:]

    data = envelope.get("data", {}) if isinstance(envelope.get("data"), dict) else {}

    # Privileged SUPERVISOR-only all_events stream (never joined anonymously!)
    socketio.emit("flight_event", sanitized, room="all_events")

    # Public flight operational status room (strictly stripped of passenger/booking PII)
    flight_number = data.get("flight_number")
    if flight_number:
        socketio.emit(
            "flight_event",
            _public_flight_envelope(envelope),
            room=f"flight:{flight_number}",
        )

    # Scoped ticket rooms (sanitized of raw passport/DOB/email)
    ticket_code = data.get("ticket_code")
    if ticket_code:
        socketio.emit("flight_event", sanitized, room=f"ticket:{ticket_code}")

    for code in data.get("ticket_codes", []) or []:
        socketio.emit("flight_event", sanitized, room=f"ticket:{code}")


def _drain_pubsub_once(pubsub) -> int:
    """Read one blocking message plus any immediately queued burst messages without throttling."""
    processed = 0
    message = pubsub.get_message(timeout=1.0)
    while message is not None:
        if message.get("data") is not None:
            raw = message.get("data")
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8")
            try:
                envelope = json.loads(raw)
                broadcast_domain_event(envelope)
                processed += 1
            except (ValueError, TypeError) as exc:
                logger.warning("Invalid event payload: %s", exc)
        # Drain queued burst messages immediately (removes legacy 20 msg/s sleep(0.05) bottleneck)
        message = pubsub.get_message(timeout=0.0)
    return processed


def redis_listener(stop_event: threading.Event | None = None) -> None:
    """Subscribe to DjangoAir Redis Pub/Sub events and push them over WebSockets."""
    while stop_event is None or not stop_event.is_set():
        client = None
        pubsub = None
        try:
            client = redis.Redis.from_url(REDIS_URL)
            pubsub = client.pubsub(ignore_subscribe_messages=True)
            pubsub.subscribe(REDIS_EVENTS_CHANNEL)
            logger.info("Subscribed to Redis channel %s", REDIS_EVENTS_CHANNEL)
            while stop_event is None or not stop_event.is_set():
                _drain_pubsub_once(pubsub)
                socketio.sleep(0)
        except (redis.RedisError, OSError, RuntimeError) as exc:
            logger.warning("Redis listener error (retrying): %s", exc)
            if stop_event is not None and stop_event.is_set():
                break
            socketio.sleep(3)
        finally:
            if pubsub is not None:
                try:
                    pubsub.close()
                except (redis.RedisError, OSError) as close_exc:
                    logger.debug("Ignoring pubsub close error: %s", close_exc)
            if client is not None:
                try:
                    client.close()
                except (redis.RedisError, OSError) as close_exc:
                    logger.debug("Ignoring redis client close error: %s", close_exc)


@app.route("/mobile-mock/")
@app.route("/")
def index():
    return render_template("index.html", app_env=_current_env())


@app.route("/mobile-mock/health")
@app.route("/health")
def health():
    with _events_lock:
        cached = len(recent_events)
    return jsonify({"status": "ok", "service": "mobile_ws", "cached_events": cached})


def _is_hardened_env() -> bool:
    return _current_env() in ("prod", "staging")


def _get_live_sid_claims(sid: str | None) -> dict | None:
    if not sid:
        return None
    claims = _sid_claims.get(sid)
    if not claims:
        return None
    exp = claims.get("exp")
    try:
        if exp is None or time.time() >= float(exp):
            _sid_claims.pop(sid, None)
            return None
    except (TypeError, ValueError):
        _sid_claims.pop(sid, None)
        return None
    return claims


@app.route("/mobile-mock/events", methods=["GET", "POST"])
def mock_events():
    """GET recent sanitized push events (staff-authenticated in prod/staging) or POST a dev test event."""
    hardened = _is_hardened_env()

    if request.method == "POST":
        if hardened:
            return jsonify({"error": "Mock event injection is disabled in production/staging"}), 403
        envelope = request.get_json(silent=True) or {}
        broadcast_domain_event(envelope)
        return jsonify({"broadcasted": True, "event": redact_pii(envelope)}), 200

    if hardened:
        claims = verify_access_token(request.headers.get("Authorization"))
        if claims is None:
            return jsonify({"error": "Authentication required to read events"}), 401
        if not is_staff_claims(claims):
            return jsonify({"error": "Staff privileges required to read events"}), 403

    with _events_lock:
        snapshot = list(recent_events)
    return jsonify({"events": snapshot}), 200


@socketio.on("connect")
def handle_connect(auth=None):
    token = None
    if isinstance(auth, dict):
        token = auth.get("token")
    if not token:
        token = request.headers.get("Authorization")
    if not token and not _is_hardened_env():
        token = request.args.get("token")

    claims = verify_access_token(token)
    sid = getattr(request, "sid", None)
    if claims and sid:
        _sid_claims[sid] = claims
        if is_supervisor_claims(claims):
            join_room("all_events")

    emit(
        "connected",
        {
            "message": "Connected to DjangoAir Mobile WebSocket API",
            "authenticated": bool(claims),
            "all_events_joined": is_supervisor_claims(claims),
        },
    )


@socketio.on("disconnect")
def handle_disconnect():
    sid = getattr(request, "sid", None)
    if sid:
        _sid_claims.pop(sid, None)
        _sid_rooms.pop(sid, None)


@socketio.on("subscribe_flight")
def handle_subscribe_flight(payload):
    flight_number = (payload or {}).get("flight_number", "").strip()
    if not flight_number:
        return
    room = f"flight:{flight_number}"
    sid = getattr(request, "sid", None)
    if sid:
        rooms = _sid_rooms.setdefault(sid, set())
        if room not in rooms and len(rooms) >= MAX_ROOMS_PER_CLIENT:
            emit("error", {"detail": f"Maximum room subscriptions ({MAX_ROOMS_PER_CLIENT}) exceeded."})
            return
        rooms.add(room)
    join_room(room)
    emit("subscribed", {"room": room, "flight_number": flight_number})


@socketio.on("unsubscribe_flight")
def handle_unsubscribe_flight(payload):
    flight_number = (payload or {}).get("flight_number", "").strip()
    if flight_number:
        room = f"flight:{flight_number}"
        sid = getattr(request, "sid", None)
        if sid and sid in _sid_rooms:
            _sid_rooms[sid].discard(room)
        leave_room(room)
        emit("unsubscribed", {"room": room})


@socketio.on("subscribe_ticket")
def handle_subscribe_ticket(payload):
    ticket_code = (payload or {}).get("ticket_code", "").strip()
    if not ticket_code:
        return
    sid = getattr(request, "sid", None)
    claims = _get_live_sid_claims(sid)
    if _is_hardened_env():
        if claims is None:
            emit(
                "error",
                {"detail": "Valid non-expired authentication required to subscribe to ticket updates."},
            )
            return
        allowed_ticket = str(claims.get("ticket_code", "")).strip().upper()
        if not is_staff_claims(claims) and allowed_ticket != ticket_code.upper():
            emit(
                "error",
                {"detail": "Not authorized to subscribe to this ticket room."},
            )
            return
    room = f"ticket:{ticket_code}"
    if sid:
        rooms = _sid_rooms.setdefault(sid, set())
        if room not in rooms and len(rooms) >= MAX_ROOMS_PER_CLIENT:
            emit("error", {"detail": f"Maximum room subscriptions ({MAX_ROOMS_PER_CLIENT}) exceeded."})
            return
        rooms.add(room)
    join_room(room)
    emit("subscribed", {"room": room, "ticket_code": ticket_code})


@socketio.on("ping_mobile")
def handle_ping():
    emit("pong_mobile", {"status": "alive"})


if __name__ == "__main__":
    socketio.start_background_task(redis_listener)
    socketio.run(app, host="0.0.0.0", port=5001)
