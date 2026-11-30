from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest
import requests
from django.core.cache import cache
from django.utils import timezone

from apps.bookings.models import Booking, BookingStatus, Ticket, TicketStatus
from apps.bookings.tasks import expire_unpaid_bookings
from apps.flights.models import Flight, FlightStatus
from apps.integrations.models import OutboxEvent, OutboxStatus, WebhookSubscription
from apps.integrations.tasks import relay_outbox_event, retry_failed_outbox_events
from apps.notifications.models import EmailLog
from apps.notifications.tasks import send_departure_reminders
from apps.privacy.tasks import purge_expired_gdpr_data
from config.telemetry import configure_sentry, scrub_sentry_event
from scripts.check_migrations_safe import inspect_migration_source, scan_migrations_directory


@pytest.mark.django_db
def test_celery_beat_expire_unpaid_bookings_releases_seats(auth_client, users, flight_setup):
    """Verify 15-minute unpaid RESERVED booking expiry cancels stale bookings & frees seat capacity."""
    cust = auth_client(users["customer"])
    flight = flight_setup["flight"]
    eco = flight_setup["eco"]

    # Create 2 bookings: one stale (>20 min old) and one fresh (<1 min old)
    b_stale = cust.post(
        "/api/v1/bookings/",
        {
            "flight_id": str(flight.id),
            "seat_type_id": str(eco.id),
            "contact_email": users["customer"].email,
            "passengers": [{"first_name": "Stale", "last_name": "Hold", "document_number": "S1"}],
        },
        format="json",
    )
    assert b_stale.status_code == 201
    b_fresh = cust.post(
        "/api/v1/bookings/",
        {
            "flight_id": str(flight.id),
            "seat_type_id": str(eco.id),
            "contact_email": users["customer"].email,
            "passengers": [{"first_name": "Fresh", "last_name": "Hold", "document_number": "F1"}],
        },
        format="json",
    )
    assert b_fresh.status_code == 201

    stale_obj = Booking.objects.get(booking_reference=b_stale.data["booking_reference"])
    Booking.objects.filter(pk=stale_obj.pk).update(created_at=timezone.now() - timedelta(minutes=20))

    res = expire_unpaid_bookings(ttl_minutes=15)
    assert res["expired_count"] == 1
    assert stale_obj.booking_reference in res["booking_references"]

    stale_obj.refresh_from_db()
    assert stale_obj.status == BookingStatus.CANCELLED
    assert stale_obj.tickets.filter(status=TicketStatus.CANCELLED).count() == 1
    assert OutboxEvent.objects.filter(event_type="booking.expired").exists()

    fresh_obj = Booking.objects.get(booking_reference=b_fresh.data["booking_reference"])
    assert fresh_obj.status == BookingStatus.RESERVED


@pytest.mark.django_db
def test_celery_beat_24h_departure_reminders_exact_once_deduplication(
    auth_client, users, flight_setup
):
    """Verify 24h departure reminder task emails PAID bookings in window and deduplicates via EmailLog."""
    cust = auth_client(users["customer"])
    dep_24h = timezone.now() + timedelta(hours=24)
    soon_flight = Flight.objects.create(
        flight_number="DA-REM24",
        origin=flight_setup["jfk"],
        destination=flight_setup["lhr"],
        airplane=flight_setup["plane"],
        departure_time=dep_24h,
        arrival_time=dep_24h + timedelta(hours=6),
        base_price=Decimal("200.00"),
        gate="D7",
        status=FlightStatus.SCHEDULED,
    )

    b = cust.post(
        "/api/v1/bookings/",
        {
            "flight_id": str(soon_flight.id),
            "seat_type_id": str(flight_setup["eco"].id),
            "contact_email": users["customer"].email,
            "passengers": [{"first_name": "Rem", "last_name": "Inder", "document_number": "RM1"}],
        },
        format="json",
    )
    assert b.status_code == 201
    cust.post(
        "/api/v1/payments/charge/",
        {"booking_reference": b.data["booking_reference"], "payment_method": "BALANCE"},
        format="json",
    )

    # First run sends exactly 1 reminder
    r1 = send_departure_reminders()
    assert r1["sent"] == 1
    assert r1["skipped"] == 0
    assert EmailLog.objects.filter(template_type="DEPARTURE_REMINDER_24H").count() == 1

    # Second run skips due to EmailLog deduplication
    r2 = send_departure_reminders()
    assert r2["sent"] == 0
    assert r2["skipped"] == 1


@pytest.mark.django_db
def test_celery_beat_exponential_backoff_webhook_retry_and_gdpr_purge_task():
    """Verify failed webhook deliveries schedule exponential backoff and recover via retry_failed_outbox_events."""
    WebhookSubscription.objects.create(
        name="Flaky Partner",
        target_url="http://flaky-partner.local/hook",
        secret="secret-key",
        events=["*"],
        is_active=True,
    )
    event = OutboxEvent.objects.create(
        event_type="booking.confirmed",
        payload={"event": "booking.confirmed", "ref": "BK-RETRY1"},
        max_attempts=3,
    )

    # First attempt fails -> status stays PENDING with next_retry_at set in future (~30s)
    with patch("apps.integrations.tasks.requests.post", side_effect=requests.Timeout("timeout")):
        res1 = relay_outbox_event(str(event.id))
    assert res1["status"] == OutboxStatus.PENDING
    event.refresh_from_db()
    assert event.attempts == 1
    assert event.next_retry_at is not None

    # Not due yet -> retry_failed_outbox_events skips it
    assert retry_failed_outbox_events()["retried"] == 0

    # Fast-forward next_retry_at -> recovers when partner comes back online!
    OutboxEvent.objects.filter(pk=event.pk).update(next_retry_at=timezone.now() - timedelta(seconds=5))

    class _OkResp:
        status_code = 200
        text = "ok"

    with patch("apps.integrations.tasks.requests.post", return_value=_OkResp()):
        retry_res = retry_failed_outbox_events()
    assert retry_res["retried"] == 1
    assert retry_res["published"] == 1
    event.refresh_from_db()
    assert event.status == OutboxStatus.PUBLISHED
    assert event.next_retry_at is None

    # GDPR retention Beat task executes cleanly
    purge_res = purge_expired_gdpr_data()
    assert "emails_redacted" in purge_res
    assert "idempotency_records_deleted" in purge_res


@pytest.mark.django_db
def test_drf_scoped_rate_throttling_returns_429_and_sentry_pii_scrubber(api_client, users):
    """Verify DRF ScopedRateThrottle enforces 429 on auth endpoints and Sentry hook scrubs PII."""
    from rest_framework.throttling import ScopedRateThrottle

    cache.clear()
    with patch.object(ScopedRateThrottle, "THROTTLE_RATES", {"auth": "2/min"}):
        payload = {"email": users["customer"].email, "password": "Password123!"}
        assert api_client.post("/api/v1/auth/login/", payload, format="json").status_code == 200
        assert api_client.post("/api/v1/auth/login/", payload, format="json").status_code == 200
        throttled = api_client.post("/api/v1/auth/login/", payload, format="json")
        assert throttled.status_code == 429

    # Sentry PII scrubber redacts emails, cards, and user block
    raw_event = {
        "message": "Error charging alice@example.com card 4242 4242 4242 4242",
        "logentry": {"formatted": "Passport passport_number=US998877 failed"},
        "exception": {"values": [{"value": "Token eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3OCJ9.abcdefgh123456"}]},
        "user": {"email": "alice@example.com"},
    }
    scrubbed = scrub_sentry_event(raw_event)
    assert "user" not in scrubbed
    assert "alice@example.com" not in scrubbed["message"]
    assert "[REDACTED_EMAIL]" in scrubbed["message"]
    assert "[REDACTED_CARD]" in scrubbed["message"]
    assert "[REDACTED_DOC]" in scrubbed["logentry"]["formatted"]
    assert "[REDACTED_JWT]" in scrubbed["exception"]["values"][0]["value"]

    # configure_sentry is a clean no-op without SENTRY_DSN, and calls sentry_sdk.init when set
    with patch.dict("os.environ", {"SENTRY_DSN": ""}, clear=False):
        assert configure_sentry(force=True) is False
    with (
        patch.dict("os.environ", {"SENTRY_DSN": "https://public@example.ingest.sentry.io/1"}, clear=False),
        patch("sentry_sdk.init") as mock_init,
    ):
        assert configure_sentry(force=True) is True
        mock_init.assert_called_once()


def test_zero_downtime_migration_safety_checker():
    """Verify all repository migrations pass zero-downtime checks and hazards are accurately detected."""
    apps_root = Path(__file__).resolve().parent.parent / "apps"
    scanned, hazards = scan_migrations_directory(apps_root)
    assert scanned >= 10
    assert hazards == [], f"Unexpected migration hazards in repo: {hazards}"

    unsafe_migration = """
from django.db import migrations, models

class Migration(migrations.Migration):
    dependencies = [("fleet", "0001_initial")]
    operations = [
        migrations.RemoveField(model_name="airplane", name="old_col"),
        migrations.AddField(model_name="airplane", name="bad_col", field=models.CharField(max_length=10)),
        migrations.AlterField(model_name="airplane", name="model_name", field=models.CharField(max_length=50, null=False)),
    ]
"""
    detected = inspect_migration_source(unsafe_migration, "synthetic_unsafe.py")
    assert {h.operation for h in detected} == {"RemoveField", "AddField", "AlterField"}

    opted_in_migration = """
from django.db import migrations

class Migration(migrations.Migration):
    dependencies = [("fleet", "0001_initial")]
    operations = [
        # safe-migration: column unused since v1.1.0 release
        migrations.RemoveField(model_name="airplane", name="old_col"),
    ]
"""
    assert inspect_migration_source(opted_in_migration, "synthetic_safe.py") == []
    assert Ticket.objects is not None
