"""Celery tasks for asynchronous, lock-free Stripe refund execution and retry recovery."""

import logging
from datetime import timedelta
from decimal import Decimal

from celery import shared_task
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from apps.bookings.models import Booking
from apps.integrations.events import publish_domain_event

from .gateway import StripeGatewayProvider
from .models import Payment, PaymentRefund, PaymentRefundStatus, PaymentStatus

logger = logging.getLogger("djangoair.payments")


@shared_task(name="payments.execute_stripe_refund")
def execute_stripe_refund(refund_id: str) -> dict:
    """Execute a pending Stripe refund strictly outside any PostgreSQL row lock."""
    # Phase 1: Short atomic transaction to claim the refund attempt
    with transaction.atomic():
        refund = (
            PaymentRefund.objects.select_for_update(of=("self",))
            .select_related("payment")
            .filter(pk=refund_id)
            .first()
        )
        if refund is None:
            return {"status": "not_found", "refund_id": refund_id}
        if refund.status == PaymentRefundStatus.SUCCEEDED:
            return {
                "status": "already_succeeded",
                "refund_id": refund_id,
                "external_refund_id": refund.external_refund_id,
            }
        if refund.provider != "stripe":
            return {"status": "skipped_non_stripe", "refund_id": refund_id}
        if refund.attempts >= refund.max_attempts:
            return {"status": "max_attempts_reached", "refund_id": refund_id}

        refund.attempts += 1
        refund.save(update_fields=["attempts"])
        payment_tx_id = refund.payment.transaction_id
        refund_amount = refund.amount
        refund_currency = refund.currency
        idem_key = refund.idempotency_key
        reason = refund.reason
        payment_id = refund.payment_id
        booking_id = refund.booking_id

    # Phase 2: External Stripe HTTP call strictly outside any DB transaction/lock
    provider = StripeGatewayProvider()
    result = provider.refund(
        transaction_id=payment_tx_id,
        amount=refund_amount,
        currency=refund_currency,
        idempotency_key=idem_key,
        reason=reason,
    )

    # Phase 3: Short atomic transaction in canonical Booking -> Payment -> PaymentRefund order
    with transaction.atomic():
        if booking_id is not None:
            Booking.objects.select_for_update(of=("self",)).filter(pk=booking_id).first()
        payment = Payment.objects.select_for_update(of=("self",)).get(pk=payment_id)
        refund = PaymentRefund.objects.select_for_update(of=("self",)).get(pk=refund_id)

        if refund.status == PaymentRefundStatus.SUCCEEDED:
            return {
                "status": "already_succeeded",
                "refund_id": refund_id,
                "external_refund_id": refund.external_refund_id,
            }

        if result.success:
            refund.status = PaymentRefundStatus.SUCCEEDED
            refund.external_refund_id = result.refund_id
            refund.failure_reason = ""
            refund.next_retry_at = None
            refund.completed_at = timezone.now()
            refund.save(
                update_fields=[
                    "status",
                    "external_refund_id",
                    "failure_reason",
                    "next_retry_at",
                    "completed_at",
                ]
            )

            new_refunded = min(
                payment.amount,
                (payment.refunded_amount + refund.amount).quantize(Decimal("0.01")),
            )
            payment.refunded_amount = new_refunded
            if new_refunded >= payment.amount:
                payment.status = PaymentStatus.REFUNDED
            else:
                payment.status = PaymentStatus.PARTIALLY_REFUNDED
            payment.save(update_fields=["refunded_amount", "status"])

            publish_domain_event(
                "payment.refunded",
                {
                    "payment_id": str(payment.id),
                    "transaction_id": payment.transaction_id,
                    "refund_id": str(refund.id),
                    "external_refund_id": refund.external_refund_id,
                    "amount": str(refund.amount),
                    "provider": "stripe",
                },
            )
            return {
                "status": "succeeded",
                "refund_id": str(refund.id),
                "external_refund_id": refund.external_refund_id,
                "payment_status": payment.status,
            }

        # Stripe refund failed -> NEVER falsely mark Payment as REFUNDED
        refund.status = PaymentRefundStatus.FAILED
        refund.failure_reason = result.failure_reason[:255]
        if refund.attempts < refund.max_attempts:
            backoff_seconds = min(60 * (2 ** max(refund.attempts - 1, 0)), 3600)
            refund.next_retry_at = timezone.now() + timedelta(seconds=backoff_seconds)
        else:
            refund.next_retry_at = None
        refund.save(update_fields=["status", "failure_reason", "next_retry_at"])

        logger.warning(
            "Stripe refund %s (attempt %s/%s) failed for %s: %s",
            refund.id,
            refund.attempts,
            refund.max_attempts,
            payment.transaction_id,
            refund.failure_reason,
        )
        return {
            "status": "failed",
            "refund_id": str(refund.id),
            "failure_reason": refund.failure_reason,
        }


@shared_task(name="payments.retry_pending_stripe_refunds")
def retry_pending_stripe_refunds(batch_size: int = 50) -> dict:
    """Celery Beat sweep retrying stale PENDING or due FAILED Stripe refunds safely."""
    now = timezone.now()
    stale_cutoff = now - timedelta(seconds=60)
    due_ids = list(
        PaymentRefund.objects.filter(provider="stripe", attempts__lt=F("max_attempts"))
        .filter(
            Q(status=PaymentRefundStatus.PENDING, created_at__lte=stale_cutoff)
            | Q(status=PaymentRefundStatus.FAILED, next_retry_at__isnull=False, next_retry_at__lte=now)
        )
        .order_by("created_at")
        .values_list("id", flat=True)[:batch_size]
    )
    retried = 0
    succeeded = 0
    failed = 0
    for rid in due_ids:
        res = execute_stripe_refund(str(rid))
        retried += 1
        if res.get("status") in ("succeeded", "already_succeeded"):
            succeeded += 1
        elif res.get("status") == "failed":
            failed += 1
    return {"retried": retried, "succeeded": succeeded, "failed": failed}
