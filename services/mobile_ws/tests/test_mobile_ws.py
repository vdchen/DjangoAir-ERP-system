import json
import os
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import jwt
import pytest

os.environ["SOCKETIO_ASYNC_MODE"] = "threading"

from app import (
    _drain_pubsub_once,
    app,
    broadcast_domain_event,
    recent_events,
    redis_listener,
    socketio,
    validate_runtime_config,
)

TEST_JWT_SECRET = "djangoair-insecure-dev-secret-key-min-32-bytes"


def _make_jwt(role: str = "CUSTOMER", *, is_superuser: bool = False, secret: str = TEST_JWT_SECRET) -> str:
    return jwt.encode(
        {
            "user_id": "11111111-1111-1111-1111-111111111111",
            "role": role,
            "is_superuser": is_superuser,
            "token_type": "access",
            "exp": int(time.time()) + 300,
        },
        secret,
        algorithm="HS256",
    )


def test_health_endpoint():
    client = app.test_client()
    resp = client.get("/mobile-mock/health")
    assert resp.status_code == 200
    assert resp.get_json()["service"] == "mobile_ws"


def test_validate_runtime_config_fails_fast_in_prod():
    # Non-prod allows dev defaults
    validate_runtime_config({"APP_ENV": "dev"})

    # Missing or default FLASK_SECRET_KEY fails in prod
    with pytest.raises(RuntimeError, match="FLASK_SECRET_KEY"):
        validate_runtime_config(
            {
                "APP_ENV": "prod",
                "FLASK_SECRET_KEY": "mobile-ws-dev-secret",
                "DJANGO_SECRET_KEY": "a" * 40,
            }
        )

    # Weak DJANGO_SECRET_KEY fails in prod
    with pytest.raises(RuntimeError, match="DJANGO_SECRET_KEY"):
        validate_runtime_config(
            {
                "APP_ENV": "prod",
                "FLASK_SECRET_KEY": "super-strong-flask-key-2026",
                "DJANGO_SECRET_KEY": "short",
            }
        )

    # Strong keys pass
    validate_runtime_config(
        {
            "APP_ENV": "prod",
            "FLASK_SECRET_KEY": "super-strong-flask-key-2026",
            "DJANGO_SECRET_KEY": "super-strong-django-secret-key-at-least-32-bytes!",
        }
    )


def test_socketio_connect_subscribe_pii_redaction_and_supervisor_all_events():
    recent_events.clear()

    # 1. Anonymous client does NOT auto-join all_events (C-3)
    anon_ws = socketio.test_client(app)
    assert anon_ws.is_connected()
    conn_msgs = anon_ws.get_received()
    assert any(
        m["name"] == "connected"
        and m["args"][0]["authenticated"] is False
        and m["args"][0]["all_events_joined"] is False
        for m in conn_msgs
    )

    # 2. Supervisor JWT client joins all_events
    sup_token = _make_jwt("SUPERVISOR")
    sup_ws = socketio.test_client(app, auth={"token": sup_token})
    assert sup_ws.is_connected()
    sup_conn = sup_ws.get_received()
    assert any(
        m["name"] == "connected"
        and m["args"][0]["authenticated"] is True
        and m["args"][0]["all_events_joined"] is True
        for m in sup_conn
    )

    anon_ws.emit("subscribe_flight", {"flight_number": "DA101-1"})
    sub_msgs = anon_ws.get_received()
    assert any(
        msg["name"] == "subscribed" and msg["args"][0]["room"] == "flight:DA101-1"
        for msg in sub_msgs
    )

    broadcast_domain_event(
        {
            "event": "passenger.boarded",
            "data": {
                "flight_number": "DA101-1",
                "gate": "B12",
                "ticket_code": "DA-TEST0001",
                "ticket_codes": ["DA-TEST0002"],
                "document_number": "PASS-SECRET-99",
                "passenger_name": "Alice Secret",
                "contact_email": "alice@example.com",
            },
        }
    )

    # Flight room only gets public operational fields (no passport/email/ticket codes!)
    anon_events = [m["args"][0] for m in anon_ws.get_received() if m["name"] == "flight_event"]
    assert len(anon_events) == 1
    assert anon_events[0]["data"] == {"flight_number": "DA101-1", "gate": "B12"}

    # Supervisor all_events stream gets event with sensitive PII redacted
    sup_events = [m["args"][0] for m in sup_ws.get_received() if m["name"] == "flight_event"]
    assert len(sup_events) == 1
    assert sup_events[0]["data"]["document_number"] == "[REDACTED]"
    assert sup_events[0]["data"]["contact_email"] == "[REDACTED]"

    anon_ws.emit("subscribe_ticket", {"ticket_code": "DA-TEST0001"})
    assert any(m["name"] == "subscribed" for m in anon_ws.get_received())

    anon_ws.emit("unsubscribe_flight", {"flight_number": "DA101-1"})
    assert any(m["name"] == "unsubscribed" for m in anon_ws.get_received())

    anon_ws.emit("ping_mobile")
    assert any(m["name"] == "pong_mobile" for m in anon_ws.get_received())

    anon_ws.disconnect()
    sup_ws.disconnect()


def test_prod_auth_guards_for_http_events_and_ticket_subscription(monkeypatch):
    monkeypatch.setenv("APP_ENV", "prod")
    monkeypatch.setenv("DJANGO_SECRET_KEY", TEST_JWT_SECRET)
    client = app.test_client()

    # POST injection blocked in prod
    assert client.post("/mobile-mock/events", json={"event": "spoofed"}).status_code == 403

    # Anonymous GET blocked in prod (C-3)
    assert client.get("/mobile-mock/events").status_code == 401

    # Customer JWT forbidden on staff events feed
    cust_jwt = _make_jwt("CUSTOMER")
    assert (
        client.get("/mobile-mock/events", headers={"Authorization": f"Bearer {cust_jwt}"}).status_code
        == 403
    )

    # Staff JWT permitted
    staff_jwt = _make_jwt("SUPERVISOR")
    ok_resp = client.get("/mobile-mock/events", headers={"Authorization": f"Bearer {staff_jwt}"})
    assert ok_resp.status_code == 200

    # Anonymous subscribe_ticket rejected in prod
    anon_ws = socketio.test_client(app)
    anon_ws.get_received()
    anon_ws.emit("subscribe_ticket", {"ticket_code": "DA-PRIVATE"})
    errs = anon_ws.get_received()
    assert any(m["name"] == "error" for m in errs)
    anon_ws.disconnect()


def test_http_index_dev_events_and_xss_free_assets():
    client = app.test_client()
    html_resp = client.get("/mobile-mock/")
    assert html_resp.status_code == 200
    html = html_resp.get_data(as_text=True)
    # Zero inline scripts & zero innerHTML (H-2 + strict CSP)
    assert "<script>" not in html
    assert "innerHTML" not in html
    assert "/mobile-mock/static/mobile_mock.js" in html

    js_path = Path(__file__).resolve().parent.parent / "static" / "mobile_mock.js"
    js_src = js_path.read_text(encoding="utf-8")
    assert "innerHTML" not in js_src

    post_resp = client.post(
        "/mobile-mock/events",
        json={"event": "flight.delayed", "data": {"flight_number": "DA202", "document_number": "P1"}},
    )
    assert post_resp.status_code == 200
    assert post_resp.get_json()["event"]["data"]["document_number"] == "[REDACTED]"

    get_resp = client.get("/mobile-mock/events")
    assert get_resp.status_code == 200
    assert any(ev.get("event") == "flight.delayed" for ev in get_resp.get_json()["events"])


def test_redis_listener_burst_drain_and_clean_resource_shutdown():
    recent_events.clear()
    fake_pubsub = MagicMock()
    fake_pubsub.get_message.side_effect = [
        {"data": json.dumps({"event": "flight.boarding", "data": {"flight_number": "DA700"}}).encode()},
        {"data": json.dumps({"event": "flight.departed", "data": {"flight_number": "DA700"}})},
        {"data": b"not-valid-json"},
        None,
    ]
    processed = _drain_pubsub_once(fake_pubsub)
    assert processed == 2
    assert any(e["event"] == "flight.boarding" for e in recent_events)
    assert any(e["event"] == "flight.departed" for e in recent_events)

    # Full listener loop cleans up pubsub & redis client on stop
    stop_event = threading.Event()
    fake_client = MagicMock()
    loop_pubsub = MagicMock()

    def _one_msg(timeout=1.0):
        stop_event.set()

    loop_pubsub.get_message.side_effect = _one_msg
    fake_client.pubsub.return_value = loop_pubsub

    with patch("app.redis.Redis.from_url", return_value=fake_client):
        redis_listener(stop_event=stop_event)

    loop_pubsub.subscribe.assert_called_once()
    loop_pubsub.close.assert_called_once()
    fake_client.close.assert_called_once()


def test_sec9_mobile_ws_passenger_staff_redaction_staging_idor_expiry_and_room_cap(monkeypatch):
    recent_events.clear()
    monkeypatch.setenv("APP_ENV", "staging")
    monkeypatch.setenv("DJANGO_SECRET_KEY", TEST_JWT_SECRET)

    # 1. Staging enforces fail-fast config validation and blocks anonymous HTTP events
    with pytest.raises(RuntimeError, match="FLASK_SECRET_KEY"):
        validate_runtime_config(
            {
                "APP_ENV": "staging",
                "FLASK_SECRET_KEY": "mobile-ws-dev-secret",
                "DJANGO_SECRET_KEY": "a" * 40,
            }
        )
    client = app.test_client()
    assert client.get("/mobile-mock/events").status_code == 401
    assert client.post("/mobile-mock/events", json={"event": "spoofed"}).status_code == 403

    # 2. Query-string ?token= is ignored in hardened envs (staging/prod)
    sup_jwt = _make_jwt("SUPERVISOR")
    qs_ws = socketio.test_client(app, query_string=f"token={sup_jwt}")
    qs_conn = qs_ws.get_received()
    assert any(
        m["name"] == "connected" and m["args"][0]["authenticated"] is False for m in qs_conn
    )
    qs_ws.disconnect()

    # 3. Regular CUSTOMER JWT cannot subscribe to arbitrary ticket room (IDOR blocked)
    cust_jwt = _make_jwt("CUSTOMER")
    cust_ws = socketio.test_client(app, auth={"token": cust_jwt})
    cust_ws.get_received()
    cust_ws.emit("subscribe_ticket", {"ticket_code": "DA-VICTIM-99"})
    cust_msgs = cust_ws.get_received()
    assert any(m["name"] == "error" for m in cust_msgs)
    cust_ws.disconnect()

    # 4. Ticket-scoped JWT can subscribe to its own ticket, and Supervisor can subscribe to any ticket
    scoped_jwt = jwt.encode(
        {
            "user_id": "11111111-1111-1111-1111-111111111111",
            "role": "CUSTOMER",
            "ticket_code": "DA-OWN-1",
            "token_type": "access",
            "exp": int(time.time()) + 300,
        },
        TEST_JWT_SECRET,
        algorithm="HS256",
    )
    scoped_ws = socketio.test_client(app, auth={"token": scoped_jwt})
    scoped_ws.get_received()
    scoped_ws.emit("subscribe_ticket", {"ticket_code": "DA-OWN-1"})
    assert any(m["name"] == "subscribed" for m in scoped_ws.get_received())
    scoped_ws.disconnect()

    # 5. Supervisor receives "passenger" and "staff" PII keys redacted
    sup_ws = socketio.test_client(app, auth={"token": sup_jwt})
    sup_ws.get_received()
    broadcast_domain_event(
        {
            "event": "passenger.checked_in",
            "data": {
                "flight_number": "DA900",
                "ticket_code": "DA-OWN-1",
                "passenger": "Jane Doe",
                "staff": "checkin@djangoair.local",
            },
        }
    )
    sup_events = [m["args"][0] for m in sup_ws.get_received() if m["name"] == "flight_event"]
    assert len(sup_events) == 1
    assert sup_events[0]["data"]["passenger"] == "[REDACTED]"
    assert sup_events[0]["data"]["staff"] == "[REDACTED]"

    # 6. Per-client room subscription cap enforced
    for i in range(25):
        sup_ws.emit("subscribe_flight", {"flight_number": f"DA{i:03d}"})
    cap_msgs = sup_ws.get_received()
    assert any(m["name"] == "error" and "maximum" in m["args"][0]["detail"].lower() for m in cap_msgs)
    sup_ws.disconnect()

