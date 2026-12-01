from datetime import timedelta

from django.db import transaction
from django.utils import timezone
from rest_framework import status

from apps.accounts.models import CustomerProfile, SocialAccount, User
from apps.bookings.models import Booking, Passenger
from apps.copilot.models import RebookingProposal
from apps.integrations.events import publish_domain_event
from apps.integrations.models import IdempotencyRecord
from apps.notifications.models import EmailLog
from apps.payments.models import Payment

from .models import (
    ConsentRecord,
    ConsentType,
    DataSubjectRequest,
    DataSubjectRequestStatus,
    DataSubjectRequestType,
)

CURRENT_PRIVACY_POLICY_VERSION = "2026.1"


class PrivacyActionError(Exception):
    def __init__(self, detail: str, *, status_code: int = status.HTTP_400_BAD_REQUEST):
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


def get_latest_consents(user: User) -> dict[str, dict]:
    """Return the latest recorded consent state per ConsentType for a user."""
    records = ConsentRecord.objects.filter(user=user).order_by("-recorded_at")
    latest: dict[str, dict] = {}
    for rec in records:
        if rec.consent_type not in latest:
            latest[rec.consent_type] = {
                "consent_type": rec.consent_type,
                "policy_version": rec.policy_version,
                "granted": rec.granted,
                "recorded_at": rec.recorded_at.isoformat(),
            }
    for choice_value, _label in ConsentType.choices:
        if choice_value not in latest:
            latest[choice_value] = {
                "consent_type": choice_value,
                "policy_version": CURRENT_PRIVACY_POLICY_VERSION,
                "granted": False,
                "recorded_at": None,
            }
    return latest


def record_consent(
    *,
    user: User,
    consent_type: str,
    granted: bool,
    policy_version: str = CURRENT_PRIVACY_POLICY_VERSION,
    ip_address: str | None = None,
    user_agent: str = "",
) -> ConsentRecord:
    """Append an immutable ConsentRecord entry for GDPR auditability."""
    return ConsentRecord.objects.create(
        user=user,
        consent_type=consent_type,
        policy_version=policy_version or CURRENT_PRIVACY_POLICY_VERSION,
        granted=granted,
        ip_address=ip_address,
        user_agent=(user_agent or "")[:255],
    )


def export_user_personal_data(user: User) -> tuple[dict, DataSubjectRequest]:
    """GDPR Article 15 / 20 Right of Access & Data Portability JSON export."""
    profile = CustomerProfile.objects.filter(user=user).first()
    social_accounts = list(
        SocialAccount.objects.filter(user=user).values("provider", "provider_uid", "linked_at")
    )
    consents = list(
        ConsentRecord.objects.filter(user=user).values(
            "consent_type", "policy_version", "granted", "recorded_at"
        )
    )

    bookings_qs = (
        Booking.objects.filter(user=user)
        .select_related("discount")
        .prefetch_related(
            "tickets__flight__origin",
            "tickets__flight__destination",
            "tickets__passenger",
            "tickets__seat_type",
        )
    )
    bookings_export = []
    booking_ids = []
    for booking in bookings_qs:
        booking_ids.append(booking.id)
        tickets_export = [
            {
                "ticket_code": t.ticket_code,
                "flight_number": t.flight.flight_number,
                "origin": t.flight.origin.code,
                "destination": t.flight.destination.code,
                "departure_time": t.flight.departure_time.isoformat(),
                "seat_number": t.seat_number,
                "seat_type": t.seat_type.name,
                "status": t.status,
                "base_fare": str(t.base_fare),
                "options_total": str(t.options_total),
                "luggage_fee": str(t.luggage_fee),
                "passenger": {
                    "first_name": t.passenger.first_name,
                    "last_name": t.passenger.last_name,
                    "document_number": t.passenger.document_number,
                    "date_of_birth": (
                        t.passenger.date_of_birth.isoformat() if t.passenger.date_of_birth else None
                    ),
                },
            }
            for t in booking.tickets.all()
        ]
        bookings_export.append(
            {
                "booking_reference": booking.booking_reference,
                "contact_email": booking.contact_email,
                "status": booking.status,
                "subtotal_amount": str(booking.subtotal_amount),
                "discount_amount": str(booking.discount_amount),
                "total_amount": str(booking.total_amount),
                "created_at": booking.created_at.isoformat(),
                "tickets": tickets_export,
            }
        )

    payments_export = [
        {
            "invoice_number": p.invoice_number,
            "transaction_id": p.transaction_id,
            "provider": p.provider,
            "amount": str(p.amount),
            "currency": p.currency,
            "status": p.status,
            "card_last4": p.card_last4,
            "paid_at": p.paid_at.isoformat() if p.paid_at else None,
        }
        for p in Payment.objects.filter(booking_id__in=booking_ids)
    ]

    proposals_export = [
        {
            "id": str(prop.id),
            "status": prop.status,
            "provider": prop.provider,
            "fee_waived": prop.fee_waived,
            "fare_difference": str(prop.fare_difference),
            "created_at": prop.created_at.isoformat(),
            "confirmed_at": prop.confirmed_at.isoformat() if prop.confirmed_at else None,
        }
        for prop in RebookingProposal.objects.filter(user=user)
    ]

    emails_export = [
        {
            "recipient": e.recipient,
            "subject": e.subject,
            "template_type": e.template_type,
            "status": e.status,
            "sent_at": e.sent_at.isoformat(),
        }
        for e in EmailLog.objects.filter(recipient__iexact=user.email)
    ]

    bundle = {
        "schema_version": "1.0",
        "exported_at": timezone.now().isoformat(),
        "policy_version": CURRENT_PRIVACY_POLICY_VERSION,
        "account": {
            "id": str(user.id),
            "email": user.email,
            "first_name": user.first_name,
            "last_name": user.last_name,
            "role": user.role,
            "date_joined": user.date_joined.isoformat(),
            "is_active": user.is_active,
        },
        "customer_profile": (
            {
                "balance": str(profile.balance),
                "phone": profile.phone,
                "passport_number": profile.passport_number,
            }
            if profile
            else None
        ),
        "social_accounts": [
            {
                "provider": s["provider"],
                "provider_uid": s["provider_uid"],
                "linked_at": s["linked_at"].isoformat(),
            }
            for s in social_accounts
        ],
        "consents": [
            {
                "consent_type": c["consent_type"],
                "policy_version": c["policy_version"],
                "granted": c["granted"],
                "recorded_at": c["recorded_at"].isoformat(),
            }
            for c in consents
        ],
        "bookings": bookings_export,
        "payments": payments_export,
        "copilot_proposals": proposals_export,
        "email_logs": emails_export,
    }

    now = timezone.now()
    dsar = DataSubjectRequest.objects.create(
        user=user,
        request_type=DataSubjectRequestType.ACCESS_EXPORT,
        status=DataSubjectRequestStatus.COMPLETED,
        requested_at=now,
        completed_at=now,
        audit_summary={
            "bookings_count": len(bookings_export),
            "payments_count": len(payments_export),
            "consents_count": len(consents),
            "emails_count": len(emails_export),
        },
    )
    return bundle, dsar


@transaction.atomic
def erase_user_personal_data(*, user: User, confirm_email: str) -> DataSubjectRequest:
    """GDPR Article 17 Right to Erasure via irreversible PII anonymization.

    Preserves financial Booking & Payment accounting records (on_delete=PROTECT)
    while scrubbing all personally identifiable fields.
    """
    if user.is_superuser:
        raise PrivacyActionError(
            "Superuser accounts cannot be self-erased via the customer GDPR endpoint.",
            status_code=status.HTTP_403_FORBIDDEN,
        )

    if confirm_email.strip().lower() != user.email.strip().lower():
        raise PrivacyActionError(
            "Confirmation email does not match your account email.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    original_email = user.email
    anon_email = f"deleted-{str(user.id)[:8]}@anonymized.local"

    # 1. Scrub User identity & disable authentication
    user.email = anon_email
    user.first_name = ""
    user.last_name = ""
    user.is_active = False
    user.set_unusable_password()
    user.save(update_fields=["email", "first_name", "last_name", "is_active", "password"])

    # 2. Delete linked OAuth social accounts
    social_deleted, _ = SocialAccount.objects.filter(user=user).delete()

    # 3. Scrub CustomerProfile PII (preserve financial balance ledger)
    profiles_scrubbed = CustomerProfile.objects.filter(user=user).update(
        phone="", passport_number=""
    )

    # 4. Scrub Booking contact_email & Passenger PII (preserve financial Booking/Ticket/Payment rows)
    user_bookings = Booking.objects.filter(user=user)
    bookings_scrubbed = user_bookings.update(contact_email=anon_email)
    passengers_scrubbed = Passenger.objects.filter(tickets__booking__user=user).distinct().update(
        first_name="Redacted",
        last_name="Passenger",
        document_number="REDACTED",
        date_of_birth=None,
    )

    # 5. Scrub EmailLog PII for the original email address
    emails_scrubbed = EmailLog.objects.filter(recipient__iexact=original_email).update(
        recipient=anon_email,
        body_preview="[REDACTED_BY_GDPR_ERASURE]",
    )

    # 6. Record immutable DSAR completion & emit domain event (no raw PII in payload!)
    now = timezone.now()
    summary = {
        "anonymized_email": anon_email,
        "social_accounts_deleted": social_deleted,
        "profiles_scrubbed": profiles_scrubbed,
        "bookings_scrubbed": bookings_scrubbed,
        "passengers_scrubbed": passengers_scrubbed,
        "emails_scrubbed": emails_scrubbed,
    }
    dsar = DataSubjectRequest.objects.create(
        user=user,
        request_type=DataSubjectRequestType.ERASURE,
        status=DataSubjectRequestStatus.COMPLETED,
        requested_at=now,
        completed_at=now,
        audit_summary=summary,
    )
    publish_domain_event(
        "privacy.user_erased",
        {
            "user_id": str(user.id),
            "dsar_id": str(dsar.id),
            "summary": summary,
        },
    )
    return dsar


def purge_expired_pii(
    *, email_retention_days: int = 365, idempotency_retention_days: int = 30
) -> dict:
    """Automated GDPR retention cleanup for stale email previews and idempotency records."""
    now = timezone.now()
    email_cutoff = now - timedelta(days=email_retention_days)
    idem_cutoff = now - timedelta(days=idempotency_retention_days)

    emails_redacted = (
        EmailLog.objects.filter(sent_at__lt=email_cutoff)
        .exclude(body_preview="[REDACTED_RETENTION]")
        .update(body_preview="[REDACTED_RETENTION]")
    )
    idempotency_deleted, _ = IdempotencyRecord.objects.filter(created_at__lt=idem_cutoff).delete()
    return {
        "emails_redacted": emails_redacted,
        "idempotency_records_deleted": idempotency_deleted,
    }
