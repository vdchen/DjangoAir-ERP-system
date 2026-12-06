#!/usr/bin/env python3
"""End-to-end smoke test exercising DjangoAir ERP v1.3 through Nginx (http://localhost:8080)."""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone

BASE_URL = os.environ.get("BASE_URL", "http://localhost:8080").rstrip("/")
MAILPIT_URL = os.environ.get("MAILPIT_URL", "http://localhost:8025").rstrip("/")


def http_req(
    url: str,
    method: str = "GET",
    body: dict | None = None,
    token: str | None = None,
    extra_headers: dict | None = None,
    raw_bytes: bool = False,
):
    headers = dict(extra_headers or {})
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read()
            if raw_bytes:
                return resp.status, raw
            text = raw.decode("utf-8")
            ct = resp.headers.get("Content-Type", "")
            return resp.status, (json.loads(text) if "application/json" in ct else text)
    except urllib.error.HTTPError as err:
        raw = err.read()
        if raw_bytes:
            return err.code, raw
        text = raw.decode("utf-8", errors="replace")
        try:
            parsed = json.loads(text)
        except Exception:
            parsed = text
        return err.code, parsed


def main():
    print("1. Checking Customer SPA (/), Staff SPA (/staff/), API readiness & mocks...")
    code, html = http_req(f"{BASE_URL}/")
    assert code == 200 and "DjangoAir" in html, f"Customer SPA check failed: {code}"

    code, html = http_req(f"{BASE_URL}/staff/")
    assert code == 200 and "Staff Operations" in html, f"Staff SPA check failed: {code}"

    code, health = http_req(f"{BASE_URL}/api/v1/health/ready/")
    assert code == 200 and health["status"] == "ok", f"Backend readiness failed: {code} {health}"

    code, ws_health = http_req(f"{BASE_URL}/mobile-mock/health")
    assert code == 200 and ws_health["service"] == "mobile_ws", f"Mobile WS health failed: {ws_health}"

    code, wh_health = http_req(f"{BASE_URL}/mock-webhook/health")
    assert code == 200 and wh_health["service"] == "webhook_mock", f"Webhook mock health failed: {wh_health}"

    print("2. Searching flights -> idempotent booking -> payment -> signed invoice PDF...")
    tomorrow = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%d")
    code, flights = http_req(
        f"{BASE_URL}/api/v1/flights/search/?destination=LHR&date={tomorrow}&passengers=1"
    )
    assert code == 200 and len(flights) >= 1, f"Flight search failed: {code} {flights}"
    flight = flights[0]
    seat = flight["seat_availability"][0]
    lunch_id = flight["options"][0]["id"]

    guest_email = f"smoke.{int(time.time())}.{uuid.uuid4().hex[:4]}@example.com"
    code, booking = http_req(
        f"{BASE_URL}/api/v1/bookings/",
        method="POST",
        extra_headers={"Idempotency-Key": f"smoke-book-{uuid.uuid4().hex}"},
        body={
            "flight_id": flight["id"],
            "seat_type_id": seat["seat_type_id"],
            "contact_email": guest_email,
            "option_ids": [lunch_id],
            "discount_code": "WELCOME10",
            "passengers": [
                {"first_name": "Smoke", "last_name": "Tester", "document_number": "SMK001"}
            ],
        },
    )
    assert code == 201, f"Booking failed: {code} {booking}"
    ref = booking["booking_reference"]
    ticket_code = booking["tickets"][0]["ticket_code"]
    guest_token = booking.get("access_token", "")
    assert guest_token, "Expected signed access_token on guest booking"

    # Verify BookingDetailView blocks unsigned access (C-3) and allows signed guest access
    unauth_code, _ = http_req(f"{BASE_URL}/api/v1/bookings/{ref}/")
    assert unauth_code in (401, 403), f"Expected 401/403 on unsigned booking lookup, got {unauth_code}"
    signed_code, _ = http_req(
        f"{BASE_URL}/api/v1/bookings/{ref}/?access_token={guest_token}"
    )
    assert signed_code == 200, f"Expected 200 with guest_access_token, got {signed_code}"

    code, paid = http_req(
        f"{BASE_URL}/api/v1/payments/charge/",
        method="POST",
        extra_headers={
            "Idempotency-Key": f"smoke-pay-{uuid.uuid4().hex}",
            "X-Booking-Access-Token": guest_token,
        },
        body={
            "booking_reference": ref,
            "payment_method": "CARD",
            "card_number": "4242424242424242",
            "exp_month": 12,
            "exp_year": 2030,
            "cvv": "424",
        },
    )
    assert code == 200 and paid["booking"]["status"] == "PAID", f"Payment failed: {code} {paid}"
    payment_id = paid["payment"]["id"]
    inv_no = paid["payment"]["invoice_number"]
    print(f"   Paid booking {ref}, ticket {ticket_code}, invoice {inv_no}")

    # Verify signed invoice PDF succeeds while unsigned is blocked
    unauth_pdf, _ = http_req(
        f"{BASE_URL}/api/v1/payments/{payment_id}/invoice.pdf", raw_bytes=True
    )
    assert unauth_pdf in (401, 403), f"Expected 401/403 on unsigned invoice PDF, got {unauth_pdf}"
    pdf_code, pdf_bytes = http_req(
        f"{BASE_URL}/api/v1/payments/{payment_id}/invoice.pdf?access_token={guest_token}",
        raw_bytes=True,
    )
    assert pdf_code == 200 and pdf_bytes.startswith(b"%PDF-"), f"Signed PDF failed: {pdf_code}"

    print("3. Verifying Celery signed password-setup email in Mailpit & logging into Personal Cabinet...")
    msg_id = None
    for _ in range(10):
        code, inbox = http_req(f"{MAILPIT_URL}/api/v1/messages")
        assert code == 200, f"Mailpit query failed: {code}"
        for m in inbox.get("messages", []):
            if any(r.get("Address") == guest_email for r in m.get("To", [])):
                msg_id = m["ID"]
                break
        if msg_id:
            break
        time.sleep(1)
    assert msg_id, f"Confirmation email not found in Mailpit for {guest_email}"

    code, msg_detail = http_req(f"{MAILPIT_URL}/api/v1/message/{msg_id}")
    email_text = msg_detail.get("Text", "")
    setup_match = re.search(r"uid=([^\s&]+)&token=([^\s&]+)", email_text)
    assert setup_match, f"Signed password-setup link missing from confirmation email: {email_text[:400]}"
    setup_uid, setup_token = setup_match.group(1), setup_match.group(2)

    chosen_password = "SmokeUser2026!Secure"
    code, reset_resp = http_req(
        f"{BASE_URL}/api/v1/auth/password/reset/confirm/",
        method="POST",
        body={"uid": setup_uid, "token": setup_token, "new_password": chosen_password},
    )
    assert code == 200, f"Password setup confirmation failed: {code} {reset_resp}"

    code, cust_login = http_req(
        f"{BASE_URL}/api/v1/auth/login/",
        method="POST",
        body={"email": guest_email, "password": chosen_password},
    )
    assert code == 200, f"Customer cabinet login failed: {code} {cust_login}"
    cust_token = cust_login["access"]

    code, cabinet = http_req(f"{BASE_URL}/api/v1/cabinet/overview/", token=cust_token)
    assert code == 200 and len(cabinet["upcoming_tickets"]) == 1

    print("4. Testing Staff Role Hierarchy (Check-in Manager -> Gate Manager -> Supervisor)...")
    code, ci_login = http_req(
        f"{BASE_URL}/api/v1/auth/login/",
        method="POST",
        body={"email": "checkin@djangoair.local", "password": "Checkin123!"},
    )
    assert code == 200
    ci_token = ci_login["access"]

    code, checked = http_req(
        f"{BASE_URL}/api/v1/staff/checkin/",
        method="POST",
        body={"ticket_code": ticket_code, "luggage_fee": "30.00"},
        token=ci_token,
    )
    assert code == 200 and checked["status"] == "CHECKED_IN", f"Staff check-in failed: {code} {checked}"

    code, gate_login = http_req(
        f"{BASE_URL}/api/v1/auth/login/",
        method="POST",
        body={"email": "gate@djangoair.local", "password": "Gate123!"},
    )
    assert code == 200
    gate_token = gate_login["access"]

    code, boarded = http_req(
        f"{BASE_URL}/api/v1/staff/gate/board/",
        method="POST",
        body={"ticket_code": ticket_code},
        token=gate_token,
    )
    assert code == 200 and boarded["status"] == "BOARDED", f"Gate boarding failed: {code} {boarded}"

    code, sup_login = http_req(
        f"{BASE_URL}/api/v1/auth/login/",
        method="POST",
        body={"email": "supervisor@djangoair.local", "password": "Supervisor123!"},
    )
    assert code == 200
    sup_token = sup_login["access"]

    print("5. Verifying HMAC-signed Webhook deliveries in hardened Flask Webhook Mock...")
    time.sleep(2)
    code, wh_events = http_req(f"{BASE_URL}/mock-webhook/events", token=sup_token)
    assert code == 200 and wh_events["count"] >= 3, f"Expected webhook deliveries, got: {code} {wh_events}"
    event_names = {ev["event"] for ev in wh_events["events"]}
    assert {"booking.confirmed", "passenger.checked_in", "passenger.boarded"}.issubset(event_names), (
        f"Missing expected webhook events: {event_names}"
    )

    print("6. Verifying Mobile WebSocket Redis event cache (hardened monitor)...")
    code, ws_events = http_req(f"{BASE_URL}/mobile-mock/events", token=sup_token)
    assert code == 200 and len(ws_events["events"]) >= 3, f"Expected WS events, got: {code} {ws_events}"

    print("\nALL END-TO-END SMOKE CHECKS PASSED SUCCESSFULLY!")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"SMOKE TEST FAILED: {exc}", file=sys.stderr)
        sys.exit(1)
