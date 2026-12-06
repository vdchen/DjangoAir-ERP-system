import json
from datetime import timedelta
from http import HTTPStatus
from typing import Any

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.accounts.models import CustomerProfile, SocialAccount, User, UserRole
from apps.accounts.tokens import blacklist_all_user_tokens
from apps.bookings.models import Booking, Passenger
from apps.copilot.models import RebookingProposal
from apps.integrations.events import publish_domain_event
from apps.integrations.exceptions import DomainError
from apps.integrations.metrics import GDPR_REQUESTS_TOTAL
from apps.integrations.models import IdempotencyRecord, OutboxEvent, WebhookDelivery
from apps.loyalty.models import LoyaltyAccount, MilesTransaction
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

_PII_PAYLOAD_KEYS = frozenset(
    {
        "email",
        "contact_email",
        "recipient",
        "first_name",
        "last_name",
        "full_name",
        "passenger_name",
        "passenger",
        "passengers",
        "document_number",
        "passport",
        "passport_number",
        "date_of_birth",
        "dob",
        "phone",
        "ip_address",
        "user_agent",
    }
)


class PrivacyActionError(DomainError):
    def __init__(self, detail: str, *, status_code: int = int(HTTPStatus.BAD_REQUEST)):
        super().__init__(detail, status_code=status_code)


def _redact_payload_for_erasure(value: Any, needles: set[str], anon_email: str) -> Any:
    """Recursively scrub user-identifying fields and string occurrences from JSON payloads."""
    if isinstance(value, str):
        lowered = value.lower()
        for needle in needles:
            if needle and needle in lowered:
                return "[REDACTED_BY_GDPR_ERASURE]"
        return value
    if isinstance(value, dict):
        result: dict[Any, Any] = {}
        for k, v in value.items():
            key_lower = str(k).lower()
            if key_lower in ("email", "contact_email", "recipient"):
                result[k] = anon_email
            elif key_lower in _PII_PAYLOAD_KEYS:
                result[k] = "[REDACTED_BY_GDPR_ERASURE]"
            else:
                result[k] = _redact_payload_for_erasure(v, needles, anon_email)
        return result
    if isinstance(value, list):
        return [_redact_payload_for_erasure(item, needles, anon_email) for item in value]
    return value


def _payload_matches_user(payload: Any, markers: set[str]) -> bool:
    if not markers:
        return False
    serialized = json.dumps(payload, default=str).lower()
    return any(marker in serialized for marker in markers if marker)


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


def has_active_consent(user: User, consent_type: str) -> bool:
    """Return True if the user's latest consent entry for `consent_type` is granted."""
    latest = (
        ConsentRecord.objects.filter(user=user, consent_type=consent_type)
        .order_by("-recorded_at")
        .first()
    )
    return bool(latest and latest.granted)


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

    loyalty_export: dict[str, Any] | None = None
    if profile:
        loyalty_acct = LoyaltyAccount.objects.filter(customer_profile=profile).first()
        if loyalty_acct:
            miles_txs = [
                {
                    "id": str(tx.id),
                    "tx_type": tx.tx_type,
                    "miles": tx.miles,
                    "booking_id": str(tx.booking_id) if tx.booking_id else None,
                    "description": tx.description,
                    "created_at": tx.created_at.isoformat(),
                }
                for tx in MilesTransaction.objects.filter(account=loyalty_acct)
            ]
            loyalty_export = {
                "tier": loyalty_acct.tier,
                "miles_balance": loyalty_acct.miles_balance,
                "lifetime_miles": loyalty_acct.lifetime_miles,
                "transactions": miles_txs,
            }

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
    booking_refs: set[str] = set()
    user_email_lower = user.email.strip().lower()
    contact_emails = {user_email_lower}
    for booking in bookings_qs:
        booking_ids.append(booking.id)
        booking_refs.add(booking.booking_reference)
        if booking.contact_email:
            contact_emails.add(booking.contact_email.strip().lower())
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
                "miles_redeemed": booking.miles_redeemed,
                "miles_discount_amount": str(booking.miles_discount_amount),
                "total_amount": str(booking.total_amount),
                "created_at": booking.created_at.isoformat(),
                "tickets": tickets_export,
            }
        )

    payments_export = [
        {
            "invoice_number": p.invoice_number,
            "transaction_id": p.transaction_id,
            "purpose": p.purpose,
            "provider": p.provider,
            "amount": str(p.amount),
            "currency": p.currency,
            "status": p.status,
            "card_last4": p.card_last4,
            "paid_at": p.paid_at.isoformat() if p.paid_at else None,
        }
        for p in Payment.objects.filter(Q(booking_id__in=booking_ids) | Q(user=user)).distinct()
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

    email_q = _build_scoped_email_log_filter(
        user=user,
        primary_email=user_email_lower,
        alt_emails=contact_emails - {user_email_lower},
        booking_refs=booking_refs,
    )
    emails_export = [
        {
            "recipient": e.recipient,
            "subject": e.subject,
            "template_type": e.template_type,
            "status": e.status,
            "sent_at": e.sent_at.isoformat(),
        }
        for e in EmailLog.objects.filter(email_q)
    ]

    bundle = {
        "schema_version": "1.1",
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
        "loyalty": loyalty_export,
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
            "loyalty_transactions_count": (
                len(loyalty_export["transactions"]) if loyalty_export else 0
            ),
        },
    )
    GDPR_REQUESTS_TOTAL.labels(request_type=DataSubjectRequestType.ACCESS_EXPORT).inc()
    return bundle, dsar


def _build_scoped_email_log_filter(
    *,
    user: User,
    primary_email: str,
    alt_emails: set[str],
    booking_refs: set[str],
) -> Q:
    """Scope EmailLog queries to the user's own email plus alternate booking emails without cross-user IDOR.

    If an alternate booking contact_email belongs to another registered User account, only EmailLog
    entries explicitly referencing one of this user's own booking_references are matched (SEC-4).
    """
    email_q = Q(recipient__iexact=primary_email)
    if not alt_emails:
        return email_q

    other_user_emails = {
        e.strip().lower()
        for e in User.objects.filter(email__in=list(alt_emails))
        .exclude(pk=user.pk)
        .values_list("email", flat=True)
    }
    ref_q = Q()
    for ref in booking_refs:
        if ref:
            ref_q |= Q(subject__icontains=ref) | Q(body_preview__icontains=ref)

    for addr in alt_emails:
        if addr in other_user_emails:
            if booking_refs:
                email_q |= Q(recipient__iexact=addr) & ref_q
        else:
            email_q |= Q(recipient__iexact=addr)
    return email_q


@transaction.atomic
def erase_user_personal_data(*, user: User, confirm_email: str) -> DataSubjectRequest:
    """GDPR Article 17 Right to Erasure via irreversible PII anonymization.

    Preserves financial Booking & Payment accounting records while scrubbing all
    personally identifiable fields across User, CustomerProfile, Passenger,
    ConsentRecord, EmailLog, RebookingProposal, IdempotencyRecord, OutboxEvent,
    and WebhookDelivery.
    """
    from apps.bookings.models import Ticket

    if user.is_superuser or user.is_staff or user.role != UserRole.CUSTOMER:
        raise PrivacyActionError(
            "Staff and superuser accounts cannot be self-erased via the customer GDPR endpoint.",
            status_code=int(HTTPStatus.FORBIDDEN),
        )

    if confirm_email.strip().lower() != user.email.strip().lower():
        raise PrivacyActionError(
            "Confirmation email does not match your account email.",
            status_code=int(HTTPStatus.BAD_REQUEST),
        )

    original_email = user.email.strip().lower()
    anon_email = f"deleted-{str(user.id)[:8]}@anonymized.local"

    # Capture high-entropy identifiers (UUID, primary email, booking_refs, ticket_codes) BEFORE scrubbing.
    # SEC-4: Never use raw document_number or short names as cross-table substring matchers.
    user_bookings = Booking.objects.filter(user=user)
    booking_refs = set(user_bookings.values_list("booking_reference", flat=True))
    ticket_codes = set(
        Ticket.objects.filter(booking__user=user).values_list("ticket_code", flat=True)
    )
    booking_emails = {
        e.strip().lower()
        for e in user_bookings.values_list("contact_email", flat=True)
        if e and e.strip()
    }
    alt_emails = booking_emails - {original_email}
    passengers_qs = Passenger.objects.filter(tickets__booking__user=user).distinct()
    passenger_docs = {
        doc.strip().lower()
        for doc in passengers_qs.values_list("document_number", flat=True)
        if doc and len(doc.strip()) >= 4
    }
    strict_markers = (
        {str(user.id).lower(), original_email}
        | {r.lower() for r in booking_refs if r}
        | {tc.lower() for tc in ticket_codes if tc}
    )
    pii_needles = {original_email} | alt_emails | passenger_docs
    full_name_clean = f"{user.first_name} {user.last_name}".strip().lower()
    if len(full_name_clean) >= 4:
        pii_needles.add(full_name_clean)

    # 1. Scrub User identity, revoke JWT refresh tokens & disable authentication
    user.email = anon_email
    user.first_name = ""
    user.last_name = ""
    user.is_active = False
    user.set_unusable_password()
    user.save(update_fields=["email", "first_name", "last_name", "is_active", "password"])
    blacklist_all_user_tokens(user)

    # 2. Delete linked OAuth social accounts
    social_deleted, _ = SocialAccount.objects.filter(user=user).delete()

    # 3. Scrub CustomerProfile PII (preserve financial balance ledger)
    profiles_scrubbed = CustomerProfile.objects.filter(user=user).update(
        phone="", passport_number=""
    )

    # 4. Scrub ConsentRecord technical PII (preserve consent audit grant/withdrawal facts)
    consents_scrubbed = ConsentRecord.objects.filter(user=user).update(
        ip_address=None, user_agent=""
    )

    # 5. Scrub Booking contact_email & Passenger PII (preserve financial Booking/Ticket/Payment rows)
    bookings_scrubbed = user_bookings.update(contact_email=anon_email)
    passengers_scrubbed = passengers_qs.update(
        first_name="Redacted",
        last_name="Passenger",
        document_number="REDACTED",
        date_of_birth=None,
    )

    # 6. Scrub EmailLog PII (strictly scoped so another user's email cannot be wiped via fake contact_email)
    email_q = _build_scoped_email_log_filter(
        user=user,
        primary_email=original_email,
        alt_emails=alt_emails,
        booking_refs=booking_refs,
    )
    emails_scrubbed = EmailLog.objects.filter(email_q).update(
        recipient=anon_email,
        body_preview="[REDACTED_BY_GDPR_ERASURE]",
        error_message="",
    )

    # 7. Scrub RebookingProposal free-text & tool traces
    proposals_scrubbed = RebookingProposal.objects.filter(user=user).update(
        rationale="[REDACTED_BY_GDPR_ERASURE]",
        tool_trace=[],
    )

    # 8. Scrub IdempotencyRecord: indexed direct update for user scope + chunked strict-marker sweep for anon rows
    user_actor_scope = f"user:{user.id}"
    idempotency_scrubbed = IdempotencyRecord.objects.filter(
        actor_scope=user_actor_scope
    ).update(response_body={"detail": "[REDACTED_BY_GDPR_ERASURE]"})
    for rec in (
        IdempotencyRecord.objects.exclude(actor_scope=user_actor_scope)
        .only("id", "response_body")
        .iterator(chunk_size=200)
    ):
        if _payload_matches_user(rec.response_body, strict_markers):
            rec.response_body = {"detail": "[REDACTED_BY_GDPR_ERASURE]"}
            rec.save(update_fields=["response_body"])
            idempotency_scrubbed += 1

    # 9. Scrub OutboxEvent & WebhookDelivery payloads via chunked iterators & strict high-entropy markers
    outbox_scrubbed = 0
    for ev in OutboxEvent.objects.all().only("id", "payload").iterator(chunk_size=200):
        if _payload_matches_user(ev.payload, strict_markers):
            ev.payload = _redact_payload_for_erasure(ev.payload, pii_needles, anon_email)
            ev.save(update_fields=["payload"])
            outbox_scrubbed += 1

    deliveries_scrubbed = 0
    for dlv in WebhookDelivery.objects.all().only("id", "payload").iterator(chunk_size=200):
        if _payload_matches_user(dlv.payload, strict_markers):
            dlv.payload = _redact_payload_for_erasure(dlv.payload, pii_needles, anon_email)
            dlv.save(update_fields=["payload"])
            deliveries_scrubbed += 1

    # 10. Record immutable DSAR completion & emit domain event (no raw PII in payload!)
    now = timezone.now()
    summary = {
        "anonymized_email": anon_email,
        "social_accounts_deleted": social_deleted,
        "profiles_scrubbed": profiles_scrubbed,
        "consents_scrubbed": consents_scrubbed,
        "bookings_scrubbed": bookings_scrubbed,
        "passengers_scrubbed": passengers_scrubbed,
        "emails_scrubbed": emails_scrubbed,
        "proposals_scrubbed": proposals_scrubbed,
        "idempotency_scrubbed": idempotency_scrubbed,
        "outbox_scrubbed": outbox_scrubbed,
        "deliveries_scrubbed": deliveries_scrubbed,
    }
    dsar = DataSubjectRequest.objects.create(
        user=user,
        request_type=DataSubjectRequestType.ERASURE,
        status=DataSubjectRequestStatus.COMPLETED,
        requested_at=now,
        completed_at=now,
        audit_summary=summary,
    )
    GDPR_REQUESTS_TOTAL.labels(request_type=DataSubjectRequestType.ERASURE).inc()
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
