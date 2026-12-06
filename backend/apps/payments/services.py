import logging
import secrets
import uuid
from dataclasses import dataclass
from decimal import Decimal
from functools import partial
from http import HTTPStatus

from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.utils import timezone

from apps.accounts.models import CustomerProfile, SocialAccount, User
from apps.accounts.tokens import build_password_setup_token
from apps.bookings.models import Booking, BookingStatus, TicketStatus
from apps.integrations.events import publish_domain_event
from apps.integrations.exceptions import DomainError, get_or_not_found
from apps.integrations.metrics import PAYMENTS_TOTAL
from apps.notifications.tasks import send_booking_confirmation_email

from .gateway import PaymentProvider, StripeGatewayProvider, get_payment_provider
from .models import (
    Payment,
    PaymentPurpose,
    PaymentRefund,
    PaymentRefundStatus,
    PaymentStatus,
    generate_invoice_number,
)

logger = logging.getLogger(__name__)


class PaymentProcessingError(DomainError):
    """Domain error raised when a payment charge cannot be completed."""

    def __init__(
        self,
        detail: str,
        *,
        status_code: int = int(HTTPStatus.BAD_REQUEST),
        payment: Payment | None = None,
        requires_action: bool = False,
        client_secret: str = "",
    ):
        super().__init__(detail, status_code=status_code)
        self.payment = payment
        self.requires_action = requires_action
        self.client_secret = client_secret


@dataclass
class PaymentChargeResult:
    booking: Booking
    payment: Payment
    password_setup_emailed: bool = False
    success: bool = True
    error_detail: str = ""
    status_code: int = int(HTTPStatus.OK)
    requires_action: bool = False
    client_secret: str = ""


@dataclass
class BalanceTopUpResult:
    payment: Payment
    transaction_id: str
    credited_amount: Decimal
    balance: Decimal


def _inc_payment_metric(provider: str, payment_status: str) -> None:
    PAYMENTS_TOTAL.labels(provider=provider, status=payment_status).inc()


def _create_payment_with_retry(**kwargs) -> Payment:
    """Create a Payment row retrying random invoice_number collisions cleanly via savepoint."""
    for _attempt in range(5):
        try:
            with transaction.atomic():
                return Payment.objects.create(
                    invoice_number=generate_invoice_number(),
                    **kwargs,
                )
        except IntegrityError as exc:
            if "invoice_number" not in str(exc).lower() and Payment.objects.filter(
                transaction_id=kwargs.get("transaction_id")
            ).exists():
                raise
            continue
    raise PaymentProcessingError(
        "Unable to allocate unique invoice number. Please retry.",
        status_code=int(HTTPStatus.SERVICE_UNAVAILABLE),
    )


def finalize_paid_booking(
    booking: Booking,
    payment: Payment,
    *,
    accrue_miles: bool = True,
    record_metric: bool = True,
) -> tuple[Booking, bool]:
    """Shared atomic booking settlement used by Checkout, Stripe Webhooks, and AI Copilot.

    Transitions booking & reserved tickets to PAID, accrues miles, emits outbox events,
    and schedules confirmation email with a one-time signed password-setup link (zero PBKDF2
    inside DB locks, zero plaintext password in Celery, never touches OAuth-linked users).
    """
    from apps.loyalty.services import accrue_miles_for_paid_booking

    booking.status = BookingStatus.PAID
    booking.save(update_fields=["status"])
    booking.tickets.filter(status=TicketStatus.RESERVED).update(status=TicketStatus.PAID)

    if accrue_miles:
        accrue_miles_for_paid_booking(booking)

    # C-4 + M-3: Never overwrite OAuth accounts and never run 1M-iteration PBKDF2 inside DB lock.
    # For passwordless guest accounts (no password and no linked social OAuth), send a signed setup token.
    password_setup_uid: str | None = None
    password_setup_token: str | None = None
    needs_password_setup = (
        not booking.user.has_usable_password()
        and not SocialAccount.objects.filter(user=booking.user).exists()
    )
    if needs_password_setup:
        password_setup_uid, password_setup_token = build_password_setup_token(booking.user)

    booking_id_str = str(booking.id)
    invoice_num = payment.invoice_number
    transaction.on_commit(
        partial(
            send_booking_confirmation_email.delay,
            booking_id=booking_id_str,
            invoice_number=invoice_num,
            password_setup_uid=password_setup_uid,
            password_setup_token=password_setup_token,
        )
    )

    if record_metric:
        transaction.on_commit(partial(_inc_payment_metric, payment.provider, payment.status))

    reloaded = (
        Booking.objects.select_related("discount")
        .prefetch_related(
            "tickets__flight__origin",
            "tickets__flight__destination",
            "tickets__passenger",
            "tickets__seat_type",
            "tickets__ticket_options__option",
        )
        .get(pk=booking.pk)
    )
    first_ticket = reloaded.tickets.first()
    flight_number = first_ticket.flight.flight_number if first_ticket else ""

    publish_domain_event(
        "booking.confirmed",
        {
            "booking_reference": reloaded.booking_reference,
            "flight_number": flight_number,
            "total_amount": str(reloaded.total_amount),
            "invoice_number": payment.invoice_number,
            "ticket_codes": [t.ticket_code for t in reloaded.tickets.all()],
        },
    )
    publish_domain_event(
        "payment.succeeded",
        {
            "booking_reference": reloaded.booking_reference,
            "transaction_id": payment.transaction_id,
            "invoice_number": payment.invoice_number,
            "amount": str(payment.amount),
            "provider": payment.provider,
        },
    )
    return reloaded, needs_password_setup


# Backwards-compatible alias for any internal callers
_finalize_paid_booking = finalize_paid_booking


def create_stripe_payment_intent(
    *,
    booking_reference: str | None = None,
    purpose: str = PaymentPurpose.BOOKING,
    amount: Decimal | None = None,
    authenticated_user: User | None = None,
    idempotency_key: str | None = None,
    provider: StripeGatewayProvider | None = None,
) -> dict:
    """Create a Stripe PaymentIntent and a PENDING Payment ledger record outside DB locks."""
    gateway = provider or get_payment_provider()
    if not isinstance(gateway, StripeGatewayProvider):
        raise PaymentProcessingError(
            "create-intent is only available when PAYMENT_PROVIDER=stripe.",
            status_code=int(HTTPStatus.BAD_REQUEST),
        )

    booking: Booking | None = None
    target_user: User | None = None
    charge_amount: Decimal
    metadata: dict[str, str] = {"purpose": purpose}

    if purpose == PaymentPurpose.TOP_UP:
        if not authenticated_user or not authenticated_user.is_authenticated:
            raise PaymentProcessingError(
                "Authentication is required for cabinet balance top-up.",
                status_code=int(HTTPStatus.UNAUTHORIZED),
            )
        if amount is None or amount <= Decimal("0.00") or amount > Decimal("10000.00"):
            raise PaymentProcessingError(
                "Top-up amount must be between $1.00 and $10,000.00.",
                status_code=int(HTTPStatus.BAD_REQUEST),
            )
        charge_amount = amount.quantize(Decimal("0.01"))
        target_user = authenticated_user
        metadata["user_id"] = str(authenticated_user.id)
        description = f"DjangoAir balance top-up ({authenticated_user.email})"
    else:
        if not booking_reference:
            raise PaymentProcessingError("booking_reference is required.")
        booking = get_or_not_found(
            Booking.objects.select_related("user"),
            detail="Booking not found.",
            booking_reference=booking_reference.strip().upper(),
        )
        if booking.status != BookingStatus.RESERVED:
            raise PaymentProcessingError(
                f"Booking cannot be paid from status '{booking.status}'."
            )
        charge_amount = booking.total_amount
        target_user = booking.user
        metadata["booking_reference"] = booking.booking_reference
        description = f"DjangoAir booking {booking.booking_reference}"

    # External Stripe HTTP call strictly outside any DB transaction/lock
    try:
        intent = gateway.create_payment_intent(
            amount=charge_amount,
            currency="USD",
            metadata=metadata,
            description=description,
            idempotency_key=idempotency_key,
        )
    except Exception as exc:
        raise PaymentProcessingError(
            f"Unable to initialize Stripe PaymentIntent: {exc}",
            status_code=int(HTTPStatus.BAD_GATEWAY),
        ) from exc

    with transaction.atomic():
        payment = _create_payment_with_retry(
            booking=booking,
            user=target_user,
            purpose=purpose,
            transaction_id=intent["payment_intent_id"],
            provider="stripe",
            amount=charge_amount,
            currency="USD",
            status=PaymentStatus.PENDING,
        )

    return {
        "payment_id": str(payment.id),
        "payment_intent_id": intent["payment_intent_id"],
        "client_secret": intent["client_secret"],
        "amount": str(charge_amount),
        "currency": "USD",
    }


def charge_booking_payment(
    *,
    booking_reference: str,
    payment_method: str,
    card_number: str = "",
    exp_month: int = 12,
    exp_year: int = 2030,
    cvv: str = "",
    cardholder_name: str = "",
    payment_method_id: str = "",
    payment_intent_id: str = "",
    idempotency_key: str | None = None,
    provider: PaymentProvider | None = None,
    authenticated_user=None,
) -> PaymentChargeResult:
    """Charge a RESERVED booking using lock-free external gateway I/O (3-phase pattern for cards)."""
    normalized_ref = booking_reference.strip().upper()

    if payment_method == "BALANCE":
        with transaction.atomic():
            booking = get_or_not_found(
                Booking.objects.select_for_update(of=("self",)).select_related("user"),
                detail="Booking not found.",
                booking_reference=normalized_ref,
            )
            if booking.status == BookingStatus.PAID:
                raise PaymentProcessingError(
                    "Booking is already paid.", status_code=int(HTTPStatus.BAD_REQUEST)
                )
            if booking.status == BookingStatus.CANCELLED:
                raise PaymentProcessingError(
                    "Cannot pay for a cancelled booking.", status_code=int(HTTPStatus.BAD_REQUEST)
                )
            if authenticated_user is None or not getattr(authenticated_user, "is_authenticated", False):
                raise PaymentProcessingError(
                    "Authentication is required to pay with cabinet balance.",
                    status_code=int(HTTPStatus.UNAUTHORIZED),
                )
            if booking.user_id != authenticated_user.id:
                raise PaymentProcessingError(
                    "You can only use cabinet balance to pay for your own booking.",
                    status_code=int(HTTPStatus.FORBIDDEN),
                )
            profile, _ = CustomerProfile.objects.get_or_create(user=booking.user)
            try:
                profile.debit(booking.total_amount)
            except ValueError as exc:
                PAYMENTS_TOTAL.labels(provider="cabinet_balance", status="FAILED").inc()
                raise PaymentProcessingError(
                    str(exc), status_code=int(HTTPStatus.PAYMENT_REQUIRED)
                ) from exc

            payment = _create_payment_with_retry(
                booking=booking,
                user=booking.user,
                purpose=PaymentPurpose.BOOKING,
                transaction_id=f"BAL-{secrets.token_hex(6).upper()}",
                provider="cabinet_balance",
                amount=booking.total_amount,
                status=PaymentStatus.SUCCEEDED,
                card_last4="BAL",
                paid_at=timezone.now(),
            )
            reloaded_booking, setup_emailed = finalize_paid_booking(booking, payment)
            return PaymentChargeResult(
                booking=reloaded_booking,
                payment=payment,
                password_setup_emailed=setup_emailed,
            )

    # --- CARD / STRIPE 3-PHASE LOCK-FREE FLOW ---
    # Phase 1: Short atomic transaction to validate booking & create/locate PENDING Payment row
    with transaction.atomic():
        booking = get_or_not_found(
            Booking.objects.select_for_update(of=("self",)).select_related("user"),
            detail="Booking not found.",
            booking_reference=normalized_ref,
        )
        if booking.status == BookingStatus.PAID:
            raise PaymentProcessingError(
                "Booking is already paid.", status_code=int(HTTPStatus.BAD_REQUEST)
            )
        if booking.status == BookingStatus.CANCELLED:
            raise PaymentProcessingError(
                "Cannot pay for a cancelled booking.", status_code=int(HTTPStatus.BAD_REQUEST)
            )
        charge_amount = booking.total_amount
        booking_id = booking.id
        booking_user_id = booking.user_id

        pending_payment: Payment | None = None
        if payment_intent_id:
            existing_pi = Payment.objects.filter(transaction_id=payment_intent_id).first()
            if existing_pi is not None:
                if (
                    existing_pi.booking_id != booking.id
                    or existing_pi.purpose != PaymentPurpose.BOOKING
                ):
                    raise PaymentProcessingError(
                        "This PaymentIntent belongs to a different booking or payment.",
                        status_code=int(HTTPStatus.CONFLICT),
                    )
                if existing_pi.status == PaymentStatus.SUCCEEDED:
                    raise PaymentProcessingError(
                        "This PaymentIntent has already been applied.",
                        status_code=int(HTTPStatus.CONFLICT),
                    )
                pending_payment = existing_pi
        if pending_payment is None:
            existing_pending = Payment.objects.filter(
                booking=booking, status=PaymentStatus.PENDING
            ).first()
            if existing_pending is not None:
                raise PaymentProcessingError(
                    "A payment attempt is already in progress for this booking. Please retry shortly.",
                    status_code=int(HTTPStatus.CONFLICT),
                    payment=existing_pending,
                )
            try:
                pending_payment = _create_payment_with_retry(
                    booking=booking,
                    user=booking.user,
                    purpose=PaymentPurpose.BOOKING,
                    transaction_id=f"PEND-{secrets.token_hex(8).upper()}",
                    provider="pending",
                    amount=charge_amount,
                    status=PaymentStatus.PENDING,
                )
            except IntegrityError as exc:
                raise PaymentProcessingError(
                    "A payment attempt is already in progress for this booking. Please retry shortly.",
                    status_code=int(HTTPStatus.CONFLICT),
                ) from exc
        pending_payment_id = pending_payment.id

    # Phase 2: External gateway HTTP call strictly OUTSIDE any PostgreSQL lock/transaction
    gateway = provider or get_payment_provider()
    result = gateway.charge(
        amount=charge_amount,
        card_number=card_number,
        exp_month=exp_month,
        exp_year=exp_year,
        cvv=cvv,
        cardholder_name=cardholder_name,
        idempotency_key=idempotency_key,
        payment_method_id=payment_method_id,
        payment_intent_id=payment_intent_id,
        metadata={
            "payment_id": str(pending_payment_id),
            "booking_reference": normalized_ref,
            "purpose": PaymentPurpose.BOOKING,
        },
    )

    # Phase 3: Short atomic transaction in canonical Booking -> Payment lock order
    late_reconciled_error: tuple[str, Payment] | None = None
    final_charge_result: PaymentChargeResult | None = None
    with transaction.atomic():
        booking = Booking.objects.select_for_update(of=("self",)).select_related("user").get(
            pk=booking_id
        )
        payment = Payment.objects.select_for_update(of=("self",)).get(pk=pending_payment_id)

        payment.provider = result.provider
        payment.card_last4 = result.card_last4[:4]
        payment.failure_reason = result.failure_reason[:255]

        # SEC-1: Fail closed if result.transaction_id is already owned by another Payment row
        if result.transaction_id:
            if (
                Payment.objects.filter(transaction_id=result.transaction_id)
                .exclude(pk=payment.pk)
                .exists()
            ):
                raise PaymentProcessingError(
                    "This PaymentIntent has already been applied to another payment.",
                    status_code=int(HTTPStatus.CONFLICT),
                )
            payment.transaction_id = result.transaction_id

        if not result.success:
            if payment.status != PaymentStatus.SUCCEEDED:
                payment.status = PaymentStatus.PENDING if result.requires_action else PaymentStatus.FAILED
                payment.save(
                    update_fields=[
                        "transaction_id",
                        "provider",
                        "card_last4",
                        "status",
                        "failure_reason",
                    ]
                )
            transaction.on_commit(partial(_inc_payment_metric, result.provider, payment.status))
            final_charge_result = PaymentChargeResult(
                booking=booking,
                payment=payment,
                success=False,
                error_detail=result.failure_reason,
                status_code=int(HTTPStatus.PAYMENT_REQUIRED),
                requires_action=result.requires_action,
                client_secret=result.client_secret,
            )
        elif booking.status == BookingStatus.CANCELLED:
            # Gateway succeeded after booking expired! Commit refund ledger & on_commit BEFORE raising 409 (SEC-2)
            payment.paid_at = timezone.now()
            if result.provider == "stripe":
                from .tasks import execute_stripe_refund

                payment.status = PaymentStatus.REFUND_PENDING
                payment.failure_reason = (
                    "Booking expired during payment; asynchronous Stripe refund initiated."
                )
                payment.save(
                    update_fields=[
                        "transaction_id",
                        "provider",
                        "card_last4",
                        "status",
                        "paid_at",
                        "failure_reason",
                    ]
                )
                refund_row = PaymentRefund.objects.create(
                    payment=payment,
                    booking=booking,
                    amount=charge_amount,
                    currency=payment.currency,
                    status=PaymentRefundStatus.PENDING,
                    provider="stripe",
                    idempotency_key=f"rfd-late-{payment.id}",
                    reason="Booking expired during Stripe charge",
                )
                transaction.on_commit(partial(execute_stripe_refund.delay, str(refund_row.id)))
                detail_msg = (
                    "Booking expired while payment was processing; an automatic refund to your "
                    "original Stripe payment method has been initiated."
                )
            else:
                profile, _ = CustomerProfile.objects.get_or_create(user_id=booking_user_id)
                profile.credit(charge_amount)
                payment.status = PaymentStatus.REFUNDED
                payment.refunded_amount = charge_amount
                payment.failure_reason = "Booking expired during payment; credited to customer balance."
                payment.save(
                    update_fields=[
                        "transaction_id",
                        "provider",
                        "card_last4",
                        "status",
                        "refunded_amount",
                        "paid_at",
                        "failure_reason",
                    ]
                )
                PaymentRefund.objects.create(
                    payment=payment,
                    booking=booking,
                    amount=charge_amount,
                    currency=payment.currency,
                    status=PaymentRefundStatus.SUCCEEDED,
                    provider="cabinet_balance",
                    external_refund_id=f"BAL-RFD-{secrets.token_hex(6).upper()}",
                    idempotency_key=f"rfd-late-{payment.id}",
                    reason="Booking expired during emulated charge",
                    completed_at=timezone.now(),
                )
                detail_msg = (
                    "Booking expired while payment was processing; the full amount was credited "
                    "to your Personal Cabinet balance."
                )
            publish_domain_event(
                "payment.late_reconciled",
                {
                    "booking_reference": booking.booking_reference,
                    "transaction_id": payment.transaction_id,
                    "refund_amount": str(charge_amount),
                    "provider": result.provider,
                },
            )
            late_reconciled_error = (detail_msg, payment)
        elif booking.status == BookingStatus.PAID:
            # Already finalized concurrently (e.g. Stripe webhook arrived first)
            final_charge_result = PaymentChargeResult(
                booking=booking,
                payment=payment,
                password_setup_emailed=False,
            )
        else:
            payment.status = PaymentStatus.SUCCEEDED
            payment.paid_at = timezone.now()
            payment.failure_reason = ""
            payment.save(
                update_fields=[
                    "transaction_id",
                    "provider",
                    "card_last4",
                    "status",
                    "paid_at",
                    "failure_reason",
                ]
            )
            reloaded_booking, setup_emailed = finalize_paid_booking(booking, payment)
            final_charge_result = PaymentChargeResult(
                booking=reloaded_booking,
                payment=payment,
                password_setup_emailed=setup_emailed,
            )

    if late_reconciled_error is not None:
        detail_msg, reconciled_payment = late_reconciled_error
        raise PaymentProcessingError(
            detail_msg,
            status_code=int(HTTPStatus.CONFLICT),
            payment=reconciled_payment,
        )

    assert final_charge_result is not None
    return final_charge_result


def top_up_customer_balance(
    *,
    user: User,
    amount: Decimal,
    card_number: str = "",
    exp_month: int = 12,
    exp_year: int = 2030,
    cvv: str = "",
    payment_method_id: str = "",
    payment_intent_id: str = "",
    idempotency_key: str | None = None,
    provider: PaymentProvider | None = None,
) -> BalanceTopUpResult:
    """Charge card outside DB lock, then atomically record immutable Payment ledger & credit balance."""
    if amount <= Decimal("0.00") or amount > Decimal("10000.00"):
        raise PaymentProcessingError(
            "Top-up amount must be between $1.00 and $10,000.00.",
            status_code=int(HTTPStatus.BAD_REQUEST),
        )
    quantized_amount = amount.quantize(Decimal("0.01"))

    # SEC-3: Pre-validate PaymentIntent ownership, purpose, and amount before touching gateway
    if payment_intent_id:
        existing_pi = Payment.objects.filter(transaction_id=payment_intent_id).first()
        if existing_pi is not None:
            if existing_pi.purpose != PaymentPurpose.TOP_UP or existing_pi.user_id != user.id:
                raise PaymentProcessingError(
                    "This PaymentIntent does not belong to your cabinet top-up.",
                    status_code=int(HTTPStatus.FORBIDDEN),
                )
            if existing_pi.amount != quantized_amount:
                raise PaymentProcessingError(
                    "Top-up amount does not match the PaymentIntent amount.",
                    status_code=int(HTTPStatus.BAD_REQUEST),
                )

    gateway = provider or get_payment_provider()
    result = gateway.charge(
        amount=quantized_amount,
        card_number=card_number,
        exp_month=exp_month,
        exp_year=exp_year,
        cvv=cvv,
        idempotency_key=idempotency_key,
        payment_method_id=payment_method_id,
        payment_intent_id=payment_intent_id,
        metadata={"purpose": PaymentPurpose.TOP_UP, "user_id": str(user.id)},
    )
    if not result.success:
        raise PaymentProcessingError(
            result.failure_reason,
            status_code=int(HTTPStatus.PAYMENT_REQUIRED),
            requires_action=result.requires_action,
            client_secret=result.client_secret,
        )

    with transaction.atomic():
        existing = Payment.objects.select_for_update(of=("self",)).filter(
            transaction_id=result.transaction_id
        ).first()
        if existing is not None:
            if existing.purpose != PaymentPurpose.TOP_UP or existing.user_id != user.id:
                raise PaymentProcessingError(
                    "This PaymentIntent does not belong to your cabinet top-up.",
                    status_code=int(HTTPStatus.FORBIDDEN),
                )
            if existing.amount != quantized_amount:
                raise PaymentProcessingError(
                    "Top-up amount does not match the PaymentIntent amount.",
                    status_code=int(HTTPStatus.BAD_REQUEST),
                )
        if existing and existing.status == PaymentStatus.SUCCEEDED:
            profile, _ = CustomerProfile.objects.get_or_create(user=user)
            return BalanceTopUpResult(
                payment=existing,
                transaction_id=existing.transaction_id,
                credited_amount=existing.amount,
                balance=profile.balance,
            )

        if existing:
            payment = existing
            payment.status = PaymentStatus.SUCCEEDED
            payment.paid_at = timezone.now()
            payment.card_last4 = result.card_last4[:4]
            payment.save(update_fields=["status", "paid_at", "card_last4"])
        else:
            payment = _create_payment_with_retry(
                booking=None,
                user=user,
                purpose=PaymentPurpose.TOP_UP,
                transaction_id=result.transaction_id,
                provider=result.provider,
                amount=quantized_amount,
                currency="USD",
                status=PaymentStatus.SUCCEEDED,
                card_last4=result.card_last4[:4],
                paid_at=timezone.now(),
            )
        profile, _ = CustomerProfile.objects.get_or_create(user=user)
        new_balance = profile.credit(quantized_amount)
        transaction.on_commit(partial(_inc_payment_metric, result.provider, "SUCCEEDED"))

    return BalanceTopUpResult(
        payment=payment,
        transaction_id=payment.transaction_id,
        credited_amount=quantized_amount,
        balance=new_balance,
    )


REFUNDABLE_PAYMENT_STATUSES = (
    PaymentStatus.SUCCEEDED,
    PaymentStatus.PARTIALLY_REFUNDED,
    PaymentStatus.REFUND_PENDING,
)


def _payment_pending_refund_total(payment: Payment) -> Decimal:
    agg = payment.refunds.filter(
        status__in=[PaymentRefundStatus.PENDING, PaymentRefundStatus.FAILED]
    ).aggregate(total=Sum("amount"))
    return (agg["total"] or Decimal("0.00")).quantize(Decimal("0.01"))


def get_booking_remaining_refundable_amount(booking: Booking) -> Decimal:
    """Return total remaining unrefunded cash across captured payments for a booking."""
    payments = list(
        Payment.objects.filter(
            booking=booking,
            status__in=REFUNDABLE_PAYMENT_STATUSES,
        ).order_by("id")
    )
    remaining = Decimal("0.00")
    for p in payments:
        reserved = (p.refunded_amount + _payment_pending_refund_total(p)).quantize(Decimal("0.01"))
        remaining += max(p.amount - reserved, Decimal("0.00"))
    return remaining.quantize(Decimal("0.01"))


def initiate_payment_refund(
    *,
    booking: Booking,
    amount: Decimal,
    reason: str,
    idempotency_seed: str,
) -> tuple[list[PaymentRefund], str]:
    """Allocate a partial or full refund across captured payments for a locked booking.

    Caller MUST hold `Booking.select_for_update(of=("self",))`.
    - `stripe` payments: create `PaymentRefund(status=PENDING)` and schedule async `execute_stripe_refund`
      via `transaction.on_commit(...)` (NEVER credits cabinet balance, NEVER prematurely sets REFUNDED).
    - `emulated_gateway` / `cabinet_balance` / other local providers: credit `CustomerProfile.balance`
      atomically and record `PaymentRefund(status=SUCCEEDED)`.

    Returns `(created_refunds, refund_destination)` where destination is `"stripe"`, `"cabinet_balance"`, or `"none"`.
    """
    from .tasks import execute_stripe_refund

    target = Decimal(amount).quantize(Decimal("0.01"))
    if target <= Decimal("0.00"):
        return [], "none"

    locked_payments = list(
        Payment.objects.select_for_update(of=("self",))
        .filter(booking=booking, status__in=REFUNDABLE_PAYMENT_STATUSES)
        .order_by("id")
    )

    created: list[PaymentRefund] = []
    remaining_to_refund = target
    used_stripe = False
    used_balance = False

    for payment in locked_payments:
        if remaining_to_refund <= Decimal("0.00"):
            break
        pending_sum = _payment_pending_refund_total(payment)
        available = max(
            payment.amount - payment.refunded_amount - pending_sum,
            Decimal("0.00"),
        ).quantize(Decimal("0.01"))
        if available <= Decimal("0.00"):
            continue

        alloc = min(remaining_to_refund, available).quantize(Decimal("0.01"))
        idem_key = f"rfd-{idempotency_seed}-{payment.id}"[:128]

        if payment.provider == "stripe":
            refund_row = PaymentRefund.objects.create(
                payment=payment,
                booking=booking,
                amount=alloc,
                currency=payment.currency,
                status=PaymentRefundStatus.PENDING,
                provider="stripe",
                idempotency_key=idem_key,
                reason=reason[:255],
            )
            if (payment.refunded_amount + pending_sum + alloc) >= payment.amount:
                payment.status = PaymentStatus.REFUND_PENDING
                payment.save(update_fields=["status"])
            transaction.on_commit(partial(execute_stripe_refund.delay, str(refund_row.id)))
            created.append(refund_row)
            used_stripe = True
        else:
            profile, _ = CustomerProfile.objects.get_or_create(user=booking.user)
            profile.credit(alloc)
            refund_row = PaymentRefund.objects.create(
                payment=payment,
                booking=booking,
                amount=alloc,
                currency=payment.currency,
                status=PaymentRefundStatus.SUCCEEDED,
                provider="cabinet_balance",
                external_refund_id=f"BAL-RFD-{secrets.token_hex(6).upper()}",
                idempotency_key=idem_key,
                reason=reason[:255],
                completed_at=timezone.now(),
            )
            new_refunded = min(
                payment.amount,
                (payment.refunded_amount + alloc).quantize(Decimal("0.01")),
            )
            payment.refunded_amount = new_refunded
            payment.status = (
                PaymentStatus.REFUNDED
                if new_refunded >= payment.amount
                else PaymentStatus.PARTIALLY_REFUNDED
            )
            payment.save(update_fields=["refunded_amount", "status"])
            created.append(refund_row)
            used_balance = True

        remaining_to_refund = (remaining_to_refund - alloc).quantize(Decimal("0.01"))

    if used_stripe and not used_balance:
        destination = "stripe"
    elif used_balance:
        destination = "cabinet_balance"
    else:
        destination = "none"
    return created, destination


@transaction.atomic
def handle_stripe_webhook_event(event: dict) -> dict:
    """Idempotently reconcile asynchronous Stripe PaymentIntent & Refund webhook events."""
    event_type = str(event.get("type", ""))
    obj = event.get("data", {}).get("object", {}) or {}
    obj_id = str(obj.get("id", "")).strip()
    if not obj_id:
        return {"handled": False, "reason": "missing_intent_id"}

    # Handle refund reconciliation webhooks (charge.refunded / refund.updated)
    if event_type in ("charge.refunded", "refund.updated"):
        pi_id = str(obj.get("payment_intent") or "").strip()
        if not pi_id:
            return {"handled": False, "reason": "missing_payment_intent"}
        payment_meta = (
            Payment.objects.filter(transaction_id=pi_id).values("id", "booking_id").first()
        )
        if payment_meta is None:
            return {"handled": False, "reason": "payment_not_found", "transaction_id": pi_id}
        if payment_meta["booking_id"] is not None:
            Booking.objects.select_for_update(of=("self",)).filter(
                pk=payment_meta["booking_id"]
            ).first()
        payment = Payment.objects.select_for_update(of=("self",)).get(pk=payment_meta["id"])

        if event_type == "charge.refunded":
            amount_refunded_cents = obj.get("amount_refunded")
            if amount_refunded_cents is not None:
                refunded_dec = min(
                    payment.amount,
                    (Decimal(int(amount_refunded_cents)) / Decimal("100")).quantize(Decimal("0.01")),
                )
                if refunded_dec > payment.refunded_amount:
                    payment.refunded_amount = refunded_dec
                    payment.status = (
                        PaymentStatus.REFUNDED
                        if refunded_dec >= payment.amount
                        else PaymentStatus.PARTIALLY_REFUNDED
                    )
                    payment.save(update_fields=["refunded_amount", "status"])
            return {"handled": True, "status": payment.status, "transaction_id": pi_id}

        # refund.updated
        refund_row = (
            PaymentRefund.objects.select_for_update(of=("self",))
            .filter(payment=payment, external_refund_id=obj_id)
            .first()
        )
        r_status = str(obj.get("status", ""))
        if refund_row is not None and r_status == "succeeded" and refund_row.status != PaymentRefundStatus.SUCCEEDED:
            refund_row.status = PaymentRefundStatus.SUCCEEDED
            refund_row.completed_at = timezone.now()
            refund_row.failure_reason = ""
            refund_row.save(update_fields=["status", "completed_at", "failure_reason"])
            new_refunded = min(
                payment.amount,
                (payment.refunded_amount + refund_row.amount).quantize(Decimal("0.01")),
            )
            payment.refunded_amount = new_refunded
            payment.status = (
                PaymentStatus.REFUNDED
                if new_refunded >= payment.amount
                else PaymentStatus.PARTIALLY_REFUNDED
            )
            payment.save(update_fields=["refunded_amount", "status"])
        return {"handled": True, "status": payment.status, "transaction_id": pi_id}

    intent_id = obj_id
    # Canonical lock hierarchy: Booking -> Payment (both with of=("self",))
    payment_meta = (
        Payment.objects.filter(transaction_id=intent_id)
        .values("id", "booking_id")
        .first()
    )
    if payment_meta is None:
        # Phase 3 crash recovery: match via Stripe metadata.payment_id if local tx_id is still PEND-*
        meta_pid = str((obj.get("metadata") or {}).get("payment_id") or "").strip()
        if meta_pid:
            try:
                parsed_pid = uuid.UUID(meta_pid)
            except ValueError:
                parsed_pid = None
            if parsed_pid is not None:
                payment_meta = (
                    Payment.objects.filter(pk=parsed_pid)
                    .values("id", "booking_id")
                    .first()
                )
    if payment_meta is None:
        return {"handled": False, "reason": "payment_not_found", "transaction_id": intent_id}

    locked_booking: Booking | None = None
    if payment_meta["booking_id"] is not None:
        locked_booking = (
            Booking.objects.select_for_update(of=("self",))
            .select_related("user")
            .get(pk=payment_meta["booking_id"])
        )

    payment = (
        Payment.objects.select_for_update(of=("self",))
        .select_related("user")
        .get(pk=payment_meta["id"])
    )

    # Heal placeholder transaction_id from Phase 1 if matched via metadata.payment_id
    if (
        payment.transaction_id != intent_id
        and payment.transaction_id.startswith("PEND-")
        and not Payment.objects.filter(transaction_id=intent_id).exclude(pk=payment.pk).exists()
    ):
        payment.transaction_id = intent_id
        payment.provider = "stripe"
        payment.save(update_fields=["transaction_id", "provider"])

    if event_type == "payment_intent.succeeded":
        if payment.status in (
            PaymentStatus.SUCCEEDED,
            PaymentStatus.REFUND_PENDING,
            PaymentStatus.PARTIALLY_REFUNDED,
            PaymentStatus.REFUNDED,
        ):
            return {"handled": True, "idempotent": True, "transaction_id": intent_id}

        # H-4: Verify amount_received & currency whenever provided by Stripe
        expected_cents = int((payment.amount * 100).quantize(Decimal("1")))
        received_cents = obj.get("amount_received")
        if received_cents is None:
            received_cents = obj.get("amount")
        if received_cents is not None and int(received_cents) != expected_cents:
            logger.error(
                "Stripe webhook amount mismatch for %s: expected=%s got=%s",
                intent_id,
                expected_cents,
                received_cents,
            )
            return {
                "handled": False,
                "reason": "amount_mismatch",
                "transaction_id": intent_id,
            }

        event_currency = obj.get("currency")
        if event_currency and str(event_currency).lower() != payment.currency.lower():
            logger.error(
                "Stripe webhook currency mismatch for %s: expected=%s got=%s",
                intent_id,
                payment.currency,
                event_currency,
            )
            return {
                "handled": False,
                "reason": "currency_mismatch",
                "transaction_id": intent_id,
            }

        if payment.purpose == PaymentPurpose.TOP_UP and payment.user is not None:
            payment.status = PaymentStatus.SUCCEEDED
            payment.paid_at = timezone.now()
            payment.failure_reason = ""
            payment.save(update_fields=["status", "paid_at", "failure_reason"])
            profile, _ = CustomerProfile.objects.get_or_create(user=payment.user)
            profile.credit(payment.amount)
            transaction.on_commit(partial(_inc_payment_metric, "stripe", "SUCCEEDED"))
            return {"handled": True, "status": PaymentStatus.SUCCEEDED, "transaction_id": intent_id}

        if locked_booking is not None and locked_booking.status == BookingStatus.CANCELLED:
            # Late Stripe success after booking expiry -> initiate real async Stripe refund (never credit balance)
            from .tasks import execute_stripe_refund

            payment.status = PaymentStatus.REFUND_PENDING
            payment.paid_at = timezone.now()
            payment.failure_reason = (
                "Late Stripe success after booking expiry; asynchronous Stripe refund initiated."
            )
            payment.save(update_fields=["status", "paid_at", "failure_reason"])
            refund_row = PaymentRefund.objects.create(
                payment=payment,
                booking=locked_booking,
                amount=payment.amount,
                currency=payment.currency,
                status=PaymentRefundStatus.PENDING,
                provider="stripe",
                idempotency_key=f"rfd-wh-late-{payment.id}",
                reason="Late Stripe webhook success after booking expiry",
            )
            transaction.on_commit(partial(execute_stripe_refund.delay, str(refund_row.id)))
            publish_domain_event(
                "payment.late_reconciled",
                {
                    "booking_reference": locked_booking.booking_reference,
                    "transaction_id": intent_id,
                    "refund_amount": str(payment.amount),
                    "provider": "stripe",
                },
            )
            return {
                "handled": True,
                "status": PaymentStatus.REFUND_PENDING,
                "stripe_refund_initiated": True,
                "refund_id": str(refund_row.id),
                "transaction_id": intent_id,
            }

        payment.status = PaymentStatus.SUCCEEDED
        payment.paid_at = timezone.now()
        payment.failure_reason = ""
        payment.save(update_fields=["status", "paid_at", "failure_reason"])
        if locked_booking is not None and locked_booking.status == BookingStatus.RESERVED:
            finalize_paid_booking(locked_booking, payment)
        else:
            transaction.on_commit(partial(_inc_payment_metric, "stripe", "SUCCEEDED"))
        return {"handled": True, "status": PaymentStatus.SUCCEEDED, "transaction_id": intent_id}

    if event_type == "payment_intent.payment_failed":
        # H-4: Terminal SUCCEEDED / REFUNDED payments MUST NEVER be overwritten by out-of-order failure events
        if payment.status in (
            PaymentStatus.SUCCEEDED,
            PaymentStatus.REFUND_PENDING,
            PaymentStatus.PARTIALLY_REFUNDED,
            PaymentStatus.REFUNDED,
        ):
            return {
                "handled": True,
                "idempotent": True,
                "ignored_terminal_state": payment.status,
                "transaction_id": intent_id,
            }
        if payment.status == PaymentStatus.FAILED:
            return {"handled": True, "idempotent": True, "transaction_id": intent_id}
        last_err = (obj.get("last_payment_error") or {}).get("message") or "Stripe payment failed."
        payment.status = PaymentStatus.FAILED
        payment.failure_reason = str(last_err)[:255]
        payment.save(update_fields=["status", "failure_reason"])
        transaction.on_commit(partial(_inc_payment_metric, "stripe", "FAILED"))
        return {"handled": True, "status": PaymentStatus.FAILED, "transaction_id": intent_id}

    return {"handled": False, "reason": "ignored_event_type", "event_type": event_type}
