import json
import logging
from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone

from apps.accounts.models import CustomerProfile, SocialAccount, SocialProvider, User, UserRole
from apps.bookings.models import Booking, Passenger
from apps.integrations.logging_utils import JsonLogFormatter, redact_pii
from apps.integrations.models import IdempotencyRecord, OutboxEvent
from apps.notifications.models import EmailLog
from apps.payments.models import Payment
from apps.privacy.models import (
    ConsentRecord,
    ConsentType,
    DataSubjectRequest,
    DataSubjectRequestStatus,
    DataSubjectRequestType,
)
from apps.privacy.services import purge_expired_pii


@pytest.mark.django_db
def test_gdpr_consent_ledger_and_dsar_export(auth_client, users, flight_setup):
    """Verify GDPR Consent Ledger append-only audit trail and Art. 15/20 Right of Access JSON export."""
    customer = users["customer"]
    profile, _ = CustomerProfile.objects.get_or_create(user=customer)
    profile.phone = "+1-555-0199"
    profile.passport_number = "P9876543"
    profile.save(update_fields=["phone", "passport_number"])

    SocialAccount.objects.create(
        user=customer,
        provider=SocialProvider.GOOGLE,
        provider_uid="google-uid-12345",
    )
    EmailLog.objects.create(
        recipient=customer.email,
        subject="Booking Confirmation",
        template_type="BOOKING_PAID",
        body_preview="Thank you for flying DjangoAir!",
    )

    client = auth_client(customer)

    # Book and pay for a flight so export includes booking, passenger, ticket, and payment records
    b_resp = client.post(
        "/api/v1/bookings/",
        {
            "flight_id": str(flight_setup["flight"].id),
            "seat_type_id": str(flight_setup["eco"].id),
            "contact_email": customer.email,
            "passengers": [
                {
                    "first_name": "Alice",
                    "last_name": "Privacy",
                    "document_number": "DOC-ALICE-01",
                }
            ],
        },
        format="json",
    )
    assert b_resp.status_code == 201
    pay_resp = client.post(
        "/api/v1/payments/charge/",
        {
            "booking_reference": b_resp.data["booking_reference"],
            "payment_method": "BALANCE",
        },
        format="json",
    )
    assert pay_resp.status_code == 200

    # 1. Consents GET -> POST grant -> POST withdraw preserves immutable append-only history
    c_init = client.get("/api/v1/privacy/consents/")
    assert c_init.status_code == 200
    assert len(c_init.data["consents"]) == len(ConsentType.choices)

    c_grant = client.post(
        "/api/v1/privacy/consents/",
        {"consent_type": ConsentType.PRIVACY_POLICY, "granted": True, "policy_version": "2026.1"},
        format="json",
    )
    assert c_grant.status_code == 201
    c_withdraw = client.post(
        "/api/v1/privacy/consents/",
        {"consent_type": ConsentType.MARKETING_EMAILS, "granted": False},
        format="json",
    )
    assert c_withdraw.status_code == 201
    assert ConsentRecord.objects.filter(user=customer).count() == 2

    # 2. DSAR JSON export contains all personal records and NEVER exposes password hash
    exp = client.get("/api/v1/privacy/export/")
    assert exp.status_code == 200
    assert "attachment" in exp["Content-Disposition"]
    bundle = exp.data["export"]
    assert bundle["account"]["email"] == customer.email
    assert "password" not in bundle["account"]
    assert bundle["customer_profile"]["passport_number"] == "P9876543"
    assert len(bundle["social_accounts"]) == 1
    assert len(bundle["consents"]) == 2
    assert len(bundle["bookings"]) == 1
    assert bundle["bookings"][0]["tickets"][0]["passenger"]["document_number"] == "DOC-ALICE-01"
    assert len(bundle["payments"]) == 1
    assert len(bundle["email_logs"]) >= 1

    # DSAR history recorded & readable by user and Supervisor
    reqs = client.get("/api/v1/privacy/requests/")
    assert reqs.status_code == 200
    assert reqs.data[0]["request_type"] == DataSubjectRequestType.ACCESS_EXPORT
    assert reqs.data[0]["status"] == DataSubjectRequestStatus.COMPLETED

    sup_reqs = auth_client(users["supervisor"]).get("/api/v1/privacy/requests/")
    assert sup_reqs.status_code == 200
    assert len(sup_reqs.data) >= 1


@pytest.mark.django_db
def test_gdpr_right_to_erasure_anonymizes_pii_while_preserving_accounting(
    auth_client, users, flight_setup
):
    """Verify Art. 17 erasure irreversibly scrubs PII while retaining financial Booking & Payment totals."""
    user = User.objects.create_user(
        email="erase.me@example.com",
        password="Password123!",
        first_name="Clara",
        last_name="GDPR",
        role=UserRole.CUSTOMER,
    )
    profile = CustomerProfile.objects.get(user=user)
    profile.phone = "+49-151-123456"
    profile.passport_number = "DE-PASS-99"
    profile.balance = Decimal("400.00")
    profile.save()

    SocialAccount.objects.create(
        user=user,
        provider=SocialProvider.GOOGLE,
        provider_uid="google-erase-uid",
    )
    EmailLog.objects.create(
        recipient="erase.me@example.com",
        subject="Your Itinerary",
        template_type="BOOKING_PAID",
        body_preview="Sensitive itinerary for Clara GDPR passport DE-PASS-99",
    )

    client = auth_client(user)
    b_resp = client.post(
        "/api/v1/bookings/",
        {
            "flight_id": str(flight_setup["flight"].id),
            "seat_type_id": str(flight_setup["eco"].id),
            "contact_email": "erase.me@example.com",
            "passengers": [
                {"first_name": "Clara", "last_name": "GDPR", "document_number": "DE-PASS-99"}
            ],
        },
        format="json",
    )
    assert b_resp.status_code == 201
    booking_ref = b_resp.data["booking_reference"]
    client.post(
        "/api/v1/payments/charge/",
        {"booking_reference": booking_ref, "payment_method": "BALANCE"},
        format="json",
    )

    # Wrong confirmation email rejected (400)
    bad = client.post(
        "/api/v1/privacy/erase/", {"confirm_email": "wrong@example.com"}, format="json"
    )
    assert bad.status_code == 400

    # Superuser self-erasure blocked (403)
    su = User.objects.create_superuser(email="root.su@example.com", password="Password123!")
    su_resp = auth_client(su).post(
        "/api/v1/privacy/erase/", {"confirm_email": "root.su@example.com"}, format="json"
    )
    assert su_resp.status_code == 403

    # Valid customer erasure succeeds
    ok = client.post(
        "/api/v1/privacy/erase/", {"confirm_email": "erase.me@example.com"}, format="json"
    )
    assert ok.status_code == 200
    assert ok.data["request_type"] == DataSubjectRequestType.ERASURE
    assert ok.data["status"] == DataSubjectRequestStatus.COMPLETED

    # Verify PII scrubbed irreversibly
    user.refresh_from_db()
    assert user.email.endswith("@anonymized.local")
    assert user.first_name == ""
    assert user.last_name == ""
    assert user.is_active is False
    assert user.has_usable_password() is False
    assert SocialAccount.objects.filter(user=user).count() == 0

    profile.refresh_from_db()
    assert profile.phone == ""
    assert profile.passport_number == ""

    # Financial accounting rows preserved intact with redacted passenger PII
    booking = Booking.objects.get(booking_reference=booking_ref)
    assert booking.total_amount == Decimal("200.00")
    assert booking.contact_email == user.email
    assert Payment.objects.filter(booking=booking).count() == 1
    passenger = Passenger.objects.get(tickets__booking=booking)
    assert passenger.first_name == "Redacted"
    assert passenger.document_number == "REDACTED"

    email_log = EmailLog.objects.filter(subject="Your Itinerary").first()
    assert email_log is not None
    assert email_log.recipient == user.email
    assert email_log.body_preview == "[REDACTED_BY_GDPR_ERASURE]"
    assert DataSubjectRequest.objects.filter(
        user=user, request_type=DataSubjectRequestType.ERASURE
    ).exists()
    assert OutboxEvent.objects.filter(event_type="privacy.user_erased").exists()


@pytest.mark.django_db
def test_gdpr_retention_purge_and_json_log_pii_redaction():
    """Verify automated retention purge and PII redaction inside JsonLogFormatter."""
    old_ts = timezone.now() - timedelta(days=400)
    old_email = EmailLog.objects.create(
        recipient="old.user@example.com",
        subject="Old Flight",
        template_type="BOOKING_PAID",
        body_preview="Old private ticket info",
        sent_at=old_ts,
    )
    IdempotencyRecord.objects.create(
        key="old-idem-key-1",
        request_method="POST",
        request_path="/api/v1/bookings/",
        request_hash="abc123",
        response_status=201,
        response_body={"ok": True},
        created_at=old_ts,
    )

    stats = purge_expired_pii(email_retention_days=365, idempotency_retention_days=30)
    assert stats["emails_redacted"] >= 1
    assert stats["idempotency_records_deleted"] >= 1
    old_email.refresh_from_db()
    assert old_email.body_preview == "[REDACTED_RETENTION]"
    assert not IdempotencyRecord.objects.filter(key="old-idem-key-1").exists()

    # Verify PII redaction in JSON structured logs
    sample = (
        "Customer alice.smith@example.com with passport_number=AB123456 paid with "
        "4242 4242 4242 4242 token eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3OCJ9.abcdefgh123456"
    )
    scrubbed = redact_pii(sample)
    assert "alice.smith@example.com" not in scrubbed
    assert "AB123456" not in scrubbed
    assert "4242 4242 4242 4242" not in scrubbed
    assert "eyJhbGci" not in scrubbed
    assert "[REDACTED_EMAIL]" in scrubbed
    assert "[REDACTED_DOC]" in scrubbed
    assert "[REDACTED_CARD]" in scrubbed
    assert "[REDACTED_JWT]" in scrubbed

    formatter = JsonLogFormatter()
    record = logging.LogRecord(
        name="djangoair.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="Failed login for %s card %s",
        args=("secret@example.com", "4111111111111111"),
        exc_info=None,
    )
    parsed = json.loads(formatter.format(record))
    assert "[REDACTED_EMAIL]" in parsed["message"]
    assert "[REDACTED_CARD]" in parsed["message"]
    assert "secret@example.com" not in parsed["message"]
