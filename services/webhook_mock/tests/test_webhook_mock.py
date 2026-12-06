import hashlib
import hmac
import json
import time
from pathlib import Path

import jwt
import pytest
from app import WEBHOOK_SECRET, app, received_events, validate_runtime_config

TEST_JWT_SECRET = "djangoair-insecure-dev-secret-key-min-32-bytes"


def _sign(body: bytes, secret: str = WEBHOOK_SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def _signed_v2_headers(
    body: bytes,
    event: str = "booking.confirmed",
    ts: str | None = None,
    secret: str = WEBHOOK_SECRET,
) -> dict:
    ts_str = ts or str(int(time.time()))
    return {
        "Content-Type": "application/json",
        "X-DjangoAir-Event": event,
        "X-DjangoAir-Timestamp": ts_str,
        "X-DjangoAir-Signature": _sign(body, secret=secret),
        "X-DjangoAir-Signature-V2": _sign(f"{ts_str}.".encode() + body, secret=secret),
    }


def _make_jwt(role: str = "SUPERVISOR", secret: str = TEST_JWT_SECRET) -> str:
    return jwt.encode(
        {
            "user_id": "22222222-2222-2222-2222-222222222222",
            "role": role,
            "is_superuser": role == "SUPERVISOR",
            "token_type": "access",
            "exp": int(time.time()) + 300,
        },
        secret,
        algorithm="HS256",
    )


def test_validate_runtime_config_fails_fast_in_prod():
    validate_runtime_config({"APP_ENV": "dev"})

    with pytest.raises(RuntimeError, match="WEBHOOK_DEFAULT_SECRET"):
        validate_runtime_config(
            {
                "APP_ENV": "prod",
                "WEBHOOK_DEFAULT_SECRET": "djangoair-webhook-dev-secret",
                "DJANGO_SECRET_KEY": "a" * 40,
            }
        )

    with pytest.raises(RuntimeError, match="DJANGO_SECRET_KEY"):
        validate_runtime_config(
            {
                "APP_ENV": "prod",
                "WEBHOOK_DEFAULT_SECRET": "prod-webhook-signing-secret-2026",
                "DJANGO_SECRET_KEY": "short",
            }
        )

    validate_runtime_config(
        {
            "APP_ENV": "prod",
            "WEBHOOK_DEFAULT_SECRET": "prod-webhook-signing-secret-2026",
            "DJANGO_SECRET_KEY": "prod-django-signing-secret-key-min-32-chars!",
        }
    )


def test_webhook_rejects_invalid_and_v1_only_replay_bypass():
    client = app.test_client()
    body = json.dumps({"event": "booking.confirmed"}).encode("utf-8")

    v1_only = client.post(
        "/mock-webhook/events",
        data=body,
        headers={
            "Content-Type": "application/json",
            "X-DjangoAir-Signature": _sign(body),
        },
    )
    assert v1_only.status_code == 401

    now_ts = str(int(time.time()))
    invalid_v2 = client.post(
        "/mock-webhook/events",
        data=body,
        headers={
            "Content-Type": "application/json",
            "X-DjangoAir-Timestamp": now_ts,
            "X-DjangoAir-Signature": _sign(body),
            "X-DjangoAir-Signature-V2": "sha256=invalid",
        },
    )
    assert invalid_v2.status_code == 401


def test_webhook_accepts_valid_v2_hmac_and_redacts_pii():
    received_events.clear()
    client = app.test_client()
    payload = {
        "event": "booking.confirmed",
        "data": {
            "booking_reference": "BK-123456",
            "contact_email": "alice@example.com",
            "passengers": [{"document_number": "US999999", "date_of_birth": "1990-01-01"}],
        },
    }
    body = json.dumps(payload).encode("utf-8")

    resp = client.post(
        "/mock-webhook/events",
        data=body,
        headers=_signed_v2_headers(body, event="booking.confirmed"),
    )
    assert resp.status_code == 200
    assert resp.get_json()["received"] is True

    listing = client.get("/mock-webhook/events")
    assert listing.status_code == 200
    assert listing.get_json()["count"] == 1
    stored = listing.get_json()["events"][0]["payload"]["data"]
    assert stored["booking_reference"] == "BK-123456"
    assert stored["contact_email"] == "[REDACTED]"
    assert stored["passengers"][0]["document_number"] == "[REDACTED]"
    assert stored["passengers"][0]["date_of_birth"] == "[REDACTED]"


def test_webhook_rejects_stale_replay_timestamp():
    client = app.test_client()
    body = json.dumps({"event": "booking.confirmed"}).encode("utf-8")
    stale_ts = "1500000000"
    resp = client.post(
        "/mock-webhook/events",
        data=body,
        headers=_signed_v2_headers(body, ts=stale_ts),
    )
    assert resp.status_code == 401
    assert "replay window" in resp.get_json()["error"]


def test_webhook_prod_auth_gate_on_get_and_delete(monkeypatch):
    received_events.clear()
    monkeypatch.setenv("APP_ENV", "prod")
    monkeypatch.setenv("WEBHOOK_DEFAULT_SECRET", "prod-webhook-signing-secret-2026")
    monkeypatch.setenv("DJANGO_SECRET_KEY", TEST_JWT_SECRET)
    client = app.test_client()

    # Unauthenticated GET/DELETE blocked in prod (C-3)
    assert client.get("/mock-webhook/events").status_code == 401
    assert client.delete("/mock-webhook/events").status_code == 401

    # Customer JWT forbidden
    cust_jwt = _make_jwt("CUSTOMER")
    assert (
        client.get("/mock-webhook/events", headers={"Authorization": f"Bearer {cust_jwt}"}).status_code
        == 403
    )

    # Staff JWT allowed
    staff_jwt = _make_jwt("SUPERVISOR")
    assert (
        client.get("/mock-webhook/events", headers={"Authorization": f"Bearer {staff_jwt}"}).status_code
        == 200
    )

    # Admin secret header allowed
    assert (
        client.delete(
            "/mock-webhook/events",
            headers={"X-Webhook-Admin-Secret": "prod-webhook-signing-secret-2026"},
        ).status_code
        == 200
    )


def test_webhook_health_ui_clear_and_xss_free_assets():
    received_events.clear()
    client = app.test_client()

    assert client.get("/mock-webhook/health").status_code == 200
    ui = client.get("/mock-webhook/")
    assert ui.status_code == 200
    html = ui.get_data(as_text=True)
    assert "<script>" not in html
    assert "onclick=" not in html
    assert "innerHTML" not in html
    assert "/mock-webhook/static/webhook_mock.js" in html

    js_path = Path(__file__).resolve().parent.parent / "static" / "webhook_mock.js"
    assert "innerHTML" not in js_path.read_text(encoding="utf-8")

    body = json.dumps({"event": "flight.cancelled"}).encode("utf-8")
    assert client.post("/mock-webhook/events", data=body).status_code == 401

    bad_ts = client.post(
        "/mock-webhook/events",
        data=body,
        headers={
            "X-DjangoAir-Timestamp": "not-an-int",
            "X-DjangoAir-Signature": _sign(body),
            "X-DjangoAir-Signature-V2": _sign(b"not-an-int." + body),
        },
    )
    assert bad_ts.status_code == 401

    now_ts = str(int(time.time()))
    bad_v1 = client.post(
        "/mock-webhook/events",
        data=body,
        headers={
            "Content-Type": "application/json",
            "X-DjangoAir-Timestamp": now_ts,
            "X-DjangoAir-Signature": "sha256=bad",
            "X-DjangoAir-Signature-V2": _sign(f"{now_ts}.".encode() + body),
        },
    )
    assert bad_v1.status_code == 401

    ok_v2 = client.post(
        "/mock-webhook/events",
        data=body,
        headers=_signed_v2_headers(body, event="flight.cancelled"),
    )
    assert ok_v2.status_code == 200

    clear_resp = client.delete("/mock-webhook/events")
    assert clear_resp.status_code == 200
    assert clear_resp.get_json()["cleared"] is True
    assert client.get("/mock-webhook/events").get_json()["count"] == 0


def test_sec9_webhook_mock_passenger_staff_redaction_and_staging_auth(monkeypatch):
    received_events.clear()
    client = app.test_client()

    # 1. "passenger" and "staff" fields are redacted on ingest
    payload = {
        "event": "passenger.checked_in",
        "data": {
            "flight_number": "DA101",
            "passenger": "Jane Doe",
            "staff": "checkin@djangoair.local",
        },
    }
    body = json.dumps(payload).encode("utf-8")
    resp = client.post(
        "/mock-webhook/events",
        data=body,
        headers=_signed_v2_headers(body, event="passenger.checked_in"),
    )
    assert resp.status_code == 200
    stored = client.get("/mock-webhook/events").get_json()["events"][0]["payload"]["data"]
    assert stored["passenger"] == "[REDACTED]"
    assert stored["staff"] == "[REDACTED]"

    # 2. Staging enforces auth gate on GET/DELETE and fails fast on default secrets
    with pytest.raises(RuntimeError, match="WEBHOOK_DEFAULT_SECRET"):
        validate_runtime_config(
            {
                "APP_ENV": "staging",
                "WEBHOOK_DEFAULT_SECRET": "djangoair-webhook-dev-secret",
                "DJANGO_SECRET_KEY": "a" * 40,
            }
        )
    monkeypatch.setenv("APP_ENV", "staging")
    monkeypatch.setenv("DJANGO_SECRET_KEY", TEST_JWT_SECRET)
    assert client.get("/mock-webhook/events").status_code == 401
    assert client.delete("/mock-webhook/events").status_code == 401

