import importlib
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.contrib import admin as django_admin
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from django.core import mail
from django.core.exceptions import ImproperlyConfigured
from django.test import RequestFactory, override_settings
from django.utils import timezone

from apps.accounts.models import CustomerProfile, User, UserRole
from apps.bookings.models import Booking, BookingStatus, Passenger, Ticket, TicketStatus
from apps.copilot.models import ProposalStatus, RebookingProposal
from apps.flights.models import Flight, FlightStatus
from apps.integrations.logging_utils import redact_pii
from apps.integrations.models import (
    IdempotencyRecord,
    OutboxEvent,
    WebhookDelivery,
    WebhookSubscription,
)
from apps.loyalty.models import LoyaltyAccount, MilesTransaction, MilesTransactionType
from apps.notifications.models import EmailLog
from apps.notifications.tasks import send_booking_confirmation_email, send_departure_reminders
from apps.privacy.models import ConsentRecord, ConsentType
from apps.privacy.views import _extract_client_ip
from config.telemetry import configure_sentry, configure_telemetry, scrub_sentry_event


def _valid_prod_env() -> dict[str, str]:
    return {
        "DJANGO_SECRET_KEY": "a-very-strong-production-secret-key-at-least-32-chars!",
        "POSTGRES_PASSWORD": "prod_strong_pg_password_987654",
        "WEBHOOK_DEFAULT_SECRET": "prod_webhook_secret_key_abcdef123456",
        "REDIS_PASSWORD": "prod_redis_password_abcdef",
        "FLASK_SECRET_KEY": "prod_flask_secret_key_abcdef123456",
        "PAYMENT_PROVIDER": "stripe",
        "STRIPE_SECRET_KEY": "sk_live_valid_secret_key_12345",
        "STRIPE_WEBHOOK_SECRET": "whsec_valid_webhook_secret_12345",
        "STRIPE_PUBLISHABLE_KEY": "pk_live_valid_publishable_12345",
        "EMAIL_BACKEND": "django.core.mail.backends.console.EmailBackend",
        "AI_COPILOT_PROVIDER": "deterministic",
    }


def test_prod_settings_strict_fail_fast_validation():
    prod = importlib.import_module("config.settings.prod")
    base = _valid_prod_env()
    prod.validate_prod_settings(base)

    # Every unsafe default / missing prod secret must fail fast
    bad_mutations = [
        {"POSTGRES_PASSWORD": "djangoair_secret"},
        {"WEBHOOK_DEFAULT_SECRET": "djangoair-webhook-dev-secret"},
        {"REDIS_PASSWORD": ""},
        {"FLASK_SECRET_KEY": "mobile-ws-dev-secret"},
        {"PAYMENT_PROVIDER": "emulated"},
        {"STRIPE_SECRET_KEY": ""},
        {"STRIPE_WEBHOOK_SECRET": "bad_prefix"},
        {"STRIPE_PUBLISHABLE_KEY": ""},
        {"EMAIL_BACKEND": "django.core.mail.backends.smtp.EmailBackend", "EMAIL_HOST": "mailpit"},
        {"GOOGLE_OAUTH_CLIENT_ID": "CHANGE_ME_CLIENT_ID"},
        {"AI_COPILOT_PROVIDER": "openai", "OPENAI_API_KEY": ""},
        {"AI_COPILOT_PROVIDER": "gemini", "GEMINI_API_KEY": "CHANGE_ME_KEY"},
    ]
    for patch_dict in bad_mutations:
        env = {**base, **patch_dict}
        with pytest.raises(ImproperlyConfigured):
            prod.validate_prod_settings(env)


def test_otel_respects_explicit_opt_out_even_with_endpoint():
    with (
        patch("config.telemetry._CONFIGURED", False),
        patch.dict(
            "os.environ",
            {
                "OTEL_TRACES_ENABLED": "0",
                "OTEL_EXPORTER_OTLP_ENDPOINT": "http://otel-collector:4318",
            },
            clear=False,
        ),
    ):
        assert configure_telemetry("djangoair-test", force=False) is False


def test_sentry_deep_scrubbing_and_pii_regexes():
    raw_event = {
        "message": 'JSON {"document_number": "US998877"} url https://api.example?key=AIzaSyDummySecretKey1234567890&id_token=tok_secret',
        "request": {
            "headers": {"Authorization": "Bearer secret", "Cookie": "sessionid=abc"},
            "data": {"card_number": "4242424242424242", "cvv": "999", "password": "MyPassword!"},
            "query_string": "id_token=supersecret&foo=bar",
        },
        "breadcrumbs": {
            "values": [{"message": "Stripe sk_live_1234567890abcdef failed for bob@example.com"}]
        },
        "extra": {"generated_password": "Air-deadbeef"},
        "exception": {
            "values": [
                {
                    "value": "Failed auth",
                    "stacktrace": {
                        "frames": [
                            {"vars": {"cvv": "123", "passport_number": "P123456", "safe": "ok"}}
                        ]
                    },
                }
            ]
        },
        "user": {"email": "bob@example.com"},
    }
    scrubbed = scrub_sentry_event(raw_event)
    assert "user" not in scrubbed
    assert "US998877" not in scrubbed["message"]
    assert "AIzaSyDummySecretKey1234567890" not in scrubbed["message"]
    assert "tok_secret" not in scrubbed["message"]
    assert scrubbed["request"]["headers"]["Authorization"] == "[REDACTED]"
    assert scrubbed["request"]["data"]["cvv"] == "[REDACTED]"
    assert scrubbed["request"]["data"]["password"] == "[REDACTED]"
    assert "supersecret" not in scrubbed["request"]["query_string"]
    assert "sk_live_1234567890abcdef" not in scrubbed["breadcrumbs"]["values"][0]["message"]
    assert scrubbed["extra"]["generated_password"] == "[REDACTED]"
    frame_vars = scrubbed["exception"]["values"][0]["stacktrace"]["frames"][0]["vars"]
    assert frame_vars["cvv"] == "[REDACTED]"
    assert frame_vars["passport_number"] == "[REDACTED]"
    assert frame_vars["safe"] == "ok"

    assert "US998877" not in redact_pii('{"document_number": "US998877"}')

    with (
        patch.dict("os.environ", {"SENTRY_DSN": "https://pub@example.ingest.sentry.io/1"}, clear=False),
        patch("sentry_sdk.init") as mock_init,
    ):
        assert configure_sentry(force=True) is True
        assert mock_init.call_args.kwargs["include_local_variables"] is False


@pytest.mark.django_db
def test_api_docs_csp_split_view_and_admin_gating(api_client, auth_client, users):
    # Dev/test mode: Swagger split view uses sidecar + external ?script= (no inline JS or CDN)
    docs = api_client.get("/api/v1/docs/")
    assert docs.status_code == 200
    html = docs.content.decode("utf-8")
    assert "cdn.jsdelivr.net" not in html
    assert "/static/drf_spectacular_sidecar/" in html
    assert "script=" in html
    assert "SwaggerUIBundle" not in html

    script_resp = api_client.get("/api/v1/docs/?script=")
    assert script_resp.status_code == 200
    assert "javascript" in script_resp["Content-Type"]
    assert "SwaggerUIBundle" in script_resp.content.decode("utf-8")

    # Prod admin gate (Q2=A): anonymous and regular customer blocked; admin/staff allowed
    with override_settings(API_DOCS_REQUIRE_ADMIN=True):
        assert api_client.get("/api/v1/docs/").status_code in (401, 403)
        assert api_client.get("/api/v1/schema/").status_code in (401, 403)
        assert auth_client(users["customer"]).get("/api/v1/docs/").status_code == 403
        assert auth_client(users["supervisor"]).get("/api/v1/docs/").status_code == 200
        assert auth_client(users["supervisor"]).get("/api/v1/schema/").status_code == 200

    # Disabled docs returns 404
    with override_settings(ENABLE_API_DOCS=False):
        assert api_client.get("/api/v1/docs/").status_code == 404

    # User admin uses proper Django UserAdmin
    assert isinstance(django_admin.site._registry[User], BaseUserAdmin)


@pytest.mark.django_db
def test_jwt_lifecycle_logout_rotation_password_change_and_reset(
    api_client, django_capture_on_commit_callbacks
):
    # Weak password rejected by Django password validators
    weak = api_client.post(
        "/api/v1/auth/register/",
        {"email": "weak@example.com", "password": "password", "first_name": "Weak", "last_name": "User"},
        format="json",
    )
    assert weak.status_code == 400

    # Strong registration succeeds
    reg = api_client.post(
        "/api/v1/auth/register/",
        {
            "email": "jwt.user@example.com",
            "password": "StrongPassword#2026!",
            "first_name": "Jwt",
            "last_name": "Tester",
        },
        format="json",
    )
    assert reg.status_code == 201
    refresh_1 = reg.data["refresh"]

    # Refresh rotates and blacklists old refresh token
    ref_resp = api_client.post("/api/v1/auth/refresh/", {"refresh": refresh_1}, format="json")
    assert ref_resp.status_code == 200
    refresh_2 = ref_resp.data["refresh"]
    assert refresh_2 != refresh_1
    reuse = api_client.post("/api/v1/auth/refresh/", {"refresh": refresh_1}, format="json")
    assert reuse.status_code == 401

    # Logout blacklists active refresh token
    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {ref_resp.data['access']}")
    logout_resp = api_client.post("/api/v1/auth/logout/", {"refresh": refresh_2}, format="json")
    assert logout_resp.status_code == 205
    after_logout = api_client.post("/api/v1/auth/refresh/", {"refresh": refresh_2}, format="json")
    assert after_logout.status_code == 401

    # Password change verifies old password and updates password
    login_resp = api_client.post(
        "/api/v1/auth/login/",
        {"email": "jwt.user@example.com", "password": "StrongPassword#2026!"},
        format="json",
    )
    assert login_resp.status_code == 200
    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {login_resp.data['access']}")
    chg = api_client.post(
        "/api/v1/auth/password/change/",
        {"old_password": "StrongPassword#2026!", "new_password": "EvenStronger#2027!"},
        format="json",
    )
    assert chg.status_code == 200
    # Old refresh token revoked by password change
    assert (
        api_client.post(
            "/api/v1/auth/refresh/", {"refresh": login_resp.data["refresh"]}, format="json"
        ).status_code
        == 401
    )

    # Password reset request + confirm flow
    api_client.credentials()
    mail.outbox.clear()
    with django_capture_on_commit_callbacks(execute=True):
        req_reset = api_client.post(
            "/api/v1/auth/password/reset/",
            {"email": "jwt.user@example.com"},
            format="json",
        )
    assert req_reset.status_code == 200
    assert len(mail.outbox) == 1
    body = mail.outbox[0].body
    assert "uid=" in body and "token=" in body
    qs = body.split("?")[1].splitlines()[0]
    params = dict(part.split("=", 1) for part in qs.split("&"))

    # Token must be redacted in EmailLog
    reset_log = EmailLog.objects.filter(template_type="PASSWORD_RESET").first()
    assert reset_log is not None
    assert params["token"] not in reset_log.body_preview

    confirm = api_client.post(
        "/api/v1/auth/password/reset/confirm/",
        {
            "uid": params["uid"],
            "token": params["token"],
            "new_password": "ResetPassword#2028!",
        },
        format="json",
    )
    assert confirm.status_code == 200
    login_after = api_client.post(
        "/api/v1/auth/login/",
        {"email": "jwt.user@example.com", "password": "ResetPassword#2028!"},
        format="json",
    )
    assert login_after.status_code == 200


@pytest.mark.django_db
def test_gdpr_completeness_staff_block_client_ip_and_loyalty_export(auth_client, users, flight_setup):
    # Non-superuser staff cannot self-erase (M-4)
    gate_resp = auth_client(users["gate"]).post(
        "/api/v1/privacy/erase/",
        {"confirm_email": users["gate"].email},
        format="json",
    )
    assert gate_resp.status_code == 403

    # _extract_client_ip prefers X-Real-IP and rejects malformed spoofed strings safely
    rf = RequestFactory()
    bad_req = rf.post("/api/v1/privacy/consents/", HTTP_X_FORWARDED_FOR="not-an-ip, bogus", REMOTE_ADDR="10.0.0.5")
    assert _extract_client_ip(bad_req) == "10.0.0.5"
    real_req = rf.post(
        "/api/v1/privacy/consents/",
        HTTP_X_REAL_IP="203.0.113.9",
        HTTP_X_FORWARDED_FOR="198.51.100.1, 203.0.113.9",
    )
    assert _extract_client_ip(real_req) == "203.0.113.9"

    # Full erasure scrubs ConsentRecord, alternate EmailLog, RebookingProposal, IdempotencyRecord, Outbox, WebhookDelivery
    user = User.objects.create_user(
        email="deep.erase@example.com",
        password="StrongPassword#2026!",
        first_name="Deep",
        last_name="Erase",
        role=UserRole.CUSTOMER,
    )
    profile = CustomerProfile.objects.get(user=user)
    loyalty = LoyaltyAccount.objects.create(
        customer_profile=profile, miles_balance=2500, lifetime_miles=2500
    )
    MilesTransaction.objects.create(
        account=loyalty,
        tx_type=MilesTransactionType.BONUS,
        miles=2500,
        description="Welcome bonus",
    )
    ConsentRecord.objects.create(
        user=user,
        consent_type=ConsentType.PRIVACY_POLICY,
        granted=True,
        ip_address="203.0.113.9",
        user_agent="Mozilla/5.0 Test",
    )
    booking = Booking.objects.create(
        user=user,
        contact_email="alt.contact@example.com",
        status=BookingStatus.PAID,
        subtotal_amount=Decimal("200.00"),
        total_amount=Decimal("200.00"),
    )
    passenger = Passenger.objects.create(
        first_name="Deep", last_name="Erase", document_number="PASS-DEEP-77"
    )
    ticket = Ticket.objects.create(
        booking=booking,
        flight=flight_setup["flight"],
        passenger=passenger,
        seat_type=flight_setup["eco"],
        seat_number="4A",
        base_fare=Decimal("200.00"),
        status=TicketStatus.PAID,
    )
    proposal = RebookingProposal.objects.create(
        user=user,
        original_ticket=ticket,
        proposed_flight=flight_setup["flight"],
        proposed_seat_type=flight_setup["eco"],
        status=ProposalStatus.PENDING_CONFIRMATION,
        rationale="Private passenger rationale for Deep Erase",
        tool_trace=[{"passenger": "Deep Erase"}],
    )
    alt_email_log = EmailLog.objects.create(
        recipient="alt.contact@example.com",
        subject="Alt Email",
        template_type="BOOKING_CONFIRMATION",
        body_preview="Private details for alt.contact@example.com",
    )
    idem = IdempotencyRecord.objects.create(
        key="gdpr-idem-1",
        request_method="POST",
        request_path="/api/v1/bookings/",
        request_hash="h1",
        response_status=201,
        response_body={"booking_reference": booking.booking_reference, "contact_email": "alt.contact@example.com"},
    )
    outbox = OutboxEvent.objects.create(
        event_type="booking.confirmed",
        payload={"booking_reference": booking.booking_reference, "contact_email": "alt.contact@example.com"},
    )
    sub = WebhookSubscription.objects.create(
        name="Audit Partner", target_url="http://partner.local/hook", secret="sec"
    )
    delivery = WebhookDelivery.objects.create(
        subscription=sub,
        event_type="booking.confirmed",
        payload={"booking_reference": booking.booking_reference, "contact_email": "alt.contact@example.com"},
        success=True,
    )

    client = auth_client(user)
    export_resp = client.get("/api/v1/privacy/export/")
    assert export_resp.status_code == 200
    assert export_resp.data["export"]["loyalty"]["miles_balance"] == 2500
    assert len(export_resp.data["export"]["loyalty"]["transactions"]) == 1

    erase_resp = client.post(
        "/api/v1/privacy/erase/",
        {"confirm_email": "deep.erase@example.com"},
        format="json",
    )
    assert erase_resp.status_code == 200

    consent = ConsentRecord.objects.get(user=user)
    assert consent.ip_address is None
    assert consent.user_agent == ""

    alt_email_log.refresh_from_db()
    assert alt_email_log.body_preview == "[REDACTED_BY_GDPR_ERASURE]"
    assert alt_email_log.recipient.endswith("@anonymized.local")

    proposal.refresh_from_db()
    assert proposal.rationale == "[REDACTED_BY_GDPR_ERASURE]"
    assert proposal.tool_trace == []

    idem.refresh_from_db()
    assert "alt.contact@example.com" not in str(idem.response_body)

    outbox.refresh_from_db()
    assert "alt.contact@example.com" not in str(outbox.payload)

    delivery.refresh_from_db()
    assert "alt.contact@example.com" not in str(delivery.payload)


@pytest.mark.django_db
def test_round_trip_departure_reminders_and_password_setup_link(users, flight_setup):
    now = timezone.now()
    outbound = Flight.objects.create(
        flight_number="DA-RT1",
        origin=flight_setup["jfk"],
        destination=flight_setup["lhr"],
        airplane=flight_setup["plane"],
        departure_time=now + timedelta(hours=24),
        arrival_time=now + timedelta(hours=30),
        base_price=Decimal("200.00"),
        gate="A1",
        status=FlightStatus.SCHEDULED,
    )
    inbound = Flight.objects.create(
        flight_number="DA-RT2",
        origin=flight_setup["lhr"],
        destination=flight_setup["jfk"],
        airplane=flight_setup["plane"],
        departure_time=now + timedelta(hours=24, minutes=30),
        arrival_time=now + timedelta(hours=31),
        base_price=Decimal("200.00"),
        gate="B2",
        status=FlightStatus.SCHEDULED,
    )
    booking = Booking.objects.create(
        user=users["customer"],
        contact_email=users["customer"].email,
        status=BookingStatus.PAID,
        subtotal_amount=Decimal("400.00"),
        total_amount=Decimal("400.00"),
    )
    pax = Passenger.objects.create(first_name="Round", last_name="Trip", document_number="RT99")
    # Outbound leg cancelled, return leg still PAID -> return leg MUST STILL get reminded!
    Ticket.objects.create(
        booking=booking,
        flight=outbound,
        passenger=pax,
        seat_type=flight_setup["eco"],
        seat_number="5A",
        base_fare=Decimal("200.00"),
        status=TicketStatus.CANCELLED,
    )
    Ticket.objects.create(
        booking=booking,
        flight=inbound,
        passenger=pax,
        seat_type=flight_setup["eco"],
        seat_number="5B",
        base_fare=Decimal("200.00"),
        status=TicketStatus.PAID,
    )

    res = send_departure_reminders()
    assert res["sent"] == 1
    assert EmailLog.objects.filter(
        template_type="DEPARTURE_REMINDER_24H",
        subject__contains="DA-RT2",
    ).exists()

    # Confirmation email with password_setup_token redacts raw token in EmailLog
    mail.outbox.clear()
    conf = send_booking_confirmation_email(
        str(booking.id),
        None,
        "INV-SETUP1",
        password_setup_uid="dWlk",
        password_setup_token="secret-one-time-token-999",
    )
    assert conf["status"] == "sent"
    assert "secret-one-time-token-999" in mail.outbox[0].body
    log = EmailLog.objects.filter(template_type="BOOKING_CONFIRMATION").first()
    assert log is not None
    assert "secret-one-time-token-999" not in log.body_preview
    assert "[REDACTED_TOKEN]" in log.body_preview
