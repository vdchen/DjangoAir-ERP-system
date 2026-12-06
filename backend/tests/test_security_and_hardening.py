import importlib
import json
import logging

import pytest
from django.core.exceptions import ImproperlyConfigured

from apps.bookings.models import Ticket, TicketStatus
from apps.integrations.logging_utils import JsonLogFormatter
from apps.notifications.models import EmailLog


@pytest.mark.django_db
def test_google_oauth_blocks_staff_account_takeover(api_client, users):
    resp = api_client.post(
        "/api/v1/auth/google/",
        {"dev_mock": True, "email": users["supervisor"].email},
        format="json",
    )
    assert resp.status_code in (401, 403)
    assert "customer" in resp.json()["detail"].lower()


@pytest.mark.django_db
def test_seat_allocation_is_contiguous_and_handles_cancellations(api_client, flight_setup):
    flight = flight_setup["flight"]
    eco = flight_setup["eco"]

    # Book 2 passengers on a fresh flight -> must allocate contiguous seats 2A and 2B (not skip 2B)
    r1 = api_client.post(
        "/api/v1/bookings/",
        {
            "flight_id": str(flight.id),
            "seat_type_id": str(eco.id),
            "contact_email": "seats1@example.com",
            "passengers": [
                {"first_name": "Alice", "last_name": "One", "document_number": "DOC1"},
                {"first_name": "Bob", "last_name": "Two", "document_number": "DOC2"},
            ],
        },
        format="json",
    )
    assert r1.status_code == 201
    seats_first = sorted(t["seat_number"] for t in r1.data["tickets"])
    assert seats_first == ["2A", "2B"]

    # Cancel E1A -> next booking must reuse E1A rather than colliding with E1B
    Ticket.objects.filter(ticket_code=r1.data["tickets"][0]["ticket_code"]).update(
        status=TicketStatus.CANCELLED
    )
    cancelled_seat = r1.data["tickets"][0]["seat_number"]
    r2 = api_client.post(
        "/api/v1/bookings/",
        {
            "flight_id": str(flight.id),
            "seat_type_id": str(eco.id),
            "contact_email": "seats2@example.com",
            "passengers": [
                {"first_name": "Carol", "last_name": "Three", "document_number": "DOC3"},
            ],
        },
        format="json",
    )
    assert r2.status_code == 201
    assert r2.data["tickets"][0]["seat_number"] == cancelled_seat


@pytest.mark.django_db
def test_flight_search_validates_query_params_without_500(api_client):
    bad_passengers = api_client.get("/api/v1/flights/search/?passengers=abc")
    assert bad_passengers.status_code == 400

    zero_passengers = api_client.get("/api/v1/flights/search/?passengers=0")
    assert zero_passengers.status_code == 400

    bad_uuid = api_client.get("/api/v1/flights/search/?destination=not-a-valid-uuid-string")
    assert bad_uuid.status_code == 400


@pytest.mark.django_db
def test_webhook_subscription_secret_is_write_only(auth_client, users):
    sup_client = auth_client(users["supervisor"])
    created = sup_client.post(
        "/api/v1/integrations/webhooks/",
        {
            "name": "Secure Partner",
            "target_url": "http://partner.local/hook",
            "secret": "super-secret-signing-key",
            "events": ["booking.confirmed"],
            "is_active": True,
        },
        format="json",
    )
    assert created.status_code == 201
    assert "secret" not in created.data

    listed = sup_client.get("/api/v1/integrations/webhooks/")
    assert listed.status_code == 200
    assert all("secret" not in item for item in listed.data)


@pytest.mark.django_db
def test_email_log_redacts_temporary_guest_password(
    api_client, flight_setup, django_capture_on_commit_callbacks
):
    b_resp = api_client.post(
        "/api/v1/bookings/",
        {
            "flight_id": str(flight_setup["flight"].id),
            "seat_type_id": str(flight_setup["eco"].id),
            "contact_email": "guest.redact@example.com",
            "passengers": [
                {"first_name": "Guest", "last_name": "User", "document_number": "GR123"}
            ],
        },
        format="json",
    )
    assert b_resp.status_code == 201
    ref = b_resp.data["booking_reference"]

    with django_capture_on_commit_callbacks(execute=True):
        pay = api_client.post(
            "/api/v1/payments/charge/",
            {
                "booking_reference": ref,
                "payment_method": "CARD",
                "card_number": "4242424242424242",
                "exp_month": 12,
                "exp_year": 2030,
                "cvv": "424",
            },
            format="json",
            HTTP_X_BOOKING_ACCESS_TOKEN=b_resp.data["access_token"],
        )
    assert pay.status_code == 200
    log = EmailLog.objects.filter(recipient="guest.redact@example.com").first()
    assert log is not None
    assert "token=[REDACTED_TOKEN]" in log.body_preview
    assert "Air-" not in log.body_preview


@pytest.mark.django_db
def test_middleware_preserves_request_id_in_http_access_log(api_client):
    captured = []

    class _CaptureHandler(logging.Handler):
        def emit(self, record):
            captured.append(json.loads(JsonLogFormatter().format(record)))

    http_logger = logging.getLogger("djangoair.http")
    prev_level = http_logger.level
    http_logger.setLevel(logging.INFO)
    handler = _CaptureHandler()
    http_logger.addHandler(handler)
    try:
        resp = api_client.get("/api/v1/health/live/", HTTP_X_REQUEST_ID="req-log-check-42")
        assert resp.status_code == 200
    finally:
        http_logger.removeHandler(handler)
        http_logger.setLevel(prev_level)

    assert any(entry["request_id"] == "req-log-check-42" for entry in captured)


def test_prod_secret_key_validation():
    prod = importlib.import_module("config.settings.prod")
    for bad in ("", "short", "djangoair-insecure-dev-secret-key-min-32-bytes", "CHANGE_ME_123456789012345678901234567890"):
        with pytest.raises(ImproperlyConfigured):
            prod.validate_prod_secret_key(bad)

    prod.validate_prod_secret_key("a-valid-strong-random-production-secret-key-2026!")
