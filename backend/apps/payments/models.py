import secrets
import uuid
from decimal import Decimal

from django.conf import settings
from django.db import models
from django.db.models import F
from django.utils import timezone

from apps.bookings.models import Booking


def generate_invoice_number() -> str:
    """Generate a 48-bit random invoice number (25 chars, fits max_length=40)."""
    return f"INV-{timezone.now().strftime('%Y%m%d')}-{secrets.token_hex(6).upper()}"


class PaymentStatus(models.TextChoices):
    PENDING = "PENDING", "Pending"
    SUCCEEDED = "SUCCEEDED", "Succeeded"
    FAILED = "FAILED", "Failed"
    REFUND_PENDING = "REFUND_PENDING", "Refund Pending"
    PARTIALLY_REFUNDED = "PARTIALLY_REFUNDED", "Partially Refunded"
    REFUNDED = "REFUNDED", "Refunded"


class PaymentPurpose(models.TextChoices):
    BOOKING = "BOOKING", "Booking Charge"
    TOP_UP = "TOP_UP", "Cabinet Balance Top-Up"


class Payment(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    booking = models.ForeignKey(
        Booking,
        on_delete=models.PROTECT,
        related_name="payments",
        null=True,
        blank=True,
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="payments",
        null=True,
        blank=True,
        db_index=False,
    )
    purpose = models.CharField(
        max_length=16,
        choices=PaymentPurpose.choices,
        default=PaymentPurpose.BOOKING,
    )
    transaction_id = models.CharField(max_length=64, unique=True)
    provider = models.CharField(max_length=40, default="emulated_gateway")
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    refunded_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    currency = models.CharField(max_length=8, default="USD")
    status = models.CharField(
        max_length=20, choices=PaymentStatus.choices, default=PaymentStatus.PENDING, db_index=True
    )
    card_last4 = models.CharField(max_length=4, blank=True)
    invoice_number = models.CharField(
        max_length=40, unique=True, default=generate_invoice_number
    )
    failure_reason = models.CharField(max_length=255, blank=True)
    paid_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["created_at"], name="idx_payment_created_at"),
            models.Index(fields=["user"], name="idx_payment_user"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(amount__gte=0),
                name="chk_payment_amount_nonneg",
            ),
            models.CheckConstraint(
                condition=models.Q(refunded_amount__gte=Decimal("0.00")),
                name="chk_payment_refunded_nonneg",
            ),
            models.CheckConstraint(
                condition=models.Q(refunded_amount__lte=F("amount")),
                name="chk_payment_refunded_lte_amount",
            ),
            models.UniqueConstraint(
                fields=["booking"],
                condition=models.Q(status=PaymentStatus.PENDING, booking__isnull=False),
                name="uq_payment_one_pending_booking",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.invoice_number} ({self.status}) ${self.amount}"


class PaymentRefundStatus(models.TextChoices):
    PENDING = "PENDING", "Pending"
    SUCCEEDED = "SUCCEEDED", "Succeeded"
    FAILED = "FAILED", "Failed"


class PaymentRefund(models.Model):
    """Auditable ledger of every partial or full refund (async Stripe Refund or cabinet balance)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    payment = models.ForeignKey(Payment, on_delete=models.PROTECT, related_name="refunds")
    booking = models.ForeignKey(
        Booking,
        on_delete=models.PROTECT,
        related_name="payment_refunds",
        null=True,
        blank=True,
    )
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    currency = models.CharField(max_length=8, default="USD")
    status = models.CharField(
        max_length=20,
        choices=PaymentRefundStatus.choices,
        default=PaymentRefundStatus.PENDING,
        db_index=True,
    )
    provider = models.CharField(max_length=40, default="cabinet_balance")
    external_refund_id = models.CharField(max_length=128, blank=True, db_index=True)
    idempotency_key = models.CharField(max_length=128, unique=True)
    reason = models.CharField(max_length=255, blank=True)
    failure_reason = models.CharField(max_length=255, blank=True)
    attempts = models.PositiveIntegerField(default=0)
    max_attempts = models.PositiveIntegerField(default=5)
    next_retry_at = models.DateTimeField(null=True, blank=True, db_index=True)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["status", "next_retry_at"], name="idx_payrefund_status_retry"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(amount__gt=Decimal("0.00")),
                name="chk_payrefund_amount_pos",
            ),
        ]

    def __str__(self) -> str:
        return f"Refund<{self.provider}> ${self.amount} [{self.status}]"
