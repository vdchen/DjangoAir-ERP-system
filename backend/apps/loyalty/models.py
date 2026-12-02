import uuid
from decimal import Decimal

from django.db import models
from django.utils import timezone

from apps.accounts.models import CustomerProfile
from apps.bookings.models import Booking


class LoyaltyTier(models.TextChoices):
    BRONZE = "BRONZE", "Bronze"
    SILVER = "SILVER", "Silver"
    GOLD = "GOLD", "Gold"
    PLATINUM = "PLATINUM", "Platinum"


TIER_RANK: dict[str, int] = {
    str(LoyaltyTier.BRONZE): 0,
    str(LoyaltyTier.SILVER): 1,
    str(LoyaltyTier.GOLD): 2,
    str(LoyaltyTier.PLATINUM): 3,
}

TIER_THRESHOLDS: list[tuple[str, int, Decimal]] = [
    (str(LoyaltyTier.PLATINUM), 75_000, Decimal("2.00")),
    (str(LoyaltyTier.GOLD), 35_000, Decimal("1.50")),
    (str(LoyaltyTier.SILVER), 10_000, Decimal("1.25")),
    (str(LoyaltyTier.BRONZE), 0, Decimal("1.00")),
]

MILES_PER_DOLLAR_REDEEM = 100  # 100 miles = $1.00
MAX_REDEMPTION_SUBTOTAL_RATIO = Decimal("0.50")


def compute_tier_for_lifetime_miles(lifetime_miles: int) -> str:
    for tier_name, threshold, _mult in TIER_THRESHOLDS:
        if lifetime_miles >= threshold:
            return tier_name
    return str(LoyaltyTier.BRONZE)


def get_tier_multiplier(tier: str) -> Decimal:
    for tier_name, _threshold, mult in TIER_THRESHOLDS:
        if tier_name == tier:
            return mult
    return Decimal("1.00")


def get_next_tier_progress(tier: str, lifetime_miles: int) -> tuple[str | None, int]:
    ordered = list(reversed(TIER_THRESHOLDS))
    for tier_name, threshold, _mult in ordered:
        if TIER_RANK[tier_name] > TIER_RANK.get(tier, 0):
            return tier_name, max(threshold - lifetime_miles, 0)
    return None, 0


class LoyaltyAccount(models.Model):
    """Frequent-flyer loyalty miles & tier state linked 1:1 to CustomerProfile."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    customer_profile = models.OneToOneField(
        CustomerProfile, on_delete=models.PROTECT, related_name="loyalty_account"
    )
    tier = models.CharField(
        max_length=16, choices=LoyaltyTier.choices, default=LoyaltyTier.BRONZE, db_index=True
    )
    miles_balance = models.PositiveIntegerField(default=0)
    lifetime_miles = models.PositiveIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self) -> str:
        return f"Loyalty<{self.customer_profile.user.email}> {self.tier} ({self.miles_balance} mi)"

    def sync_tier(self) -> str:
        computed = compute_tier_for_lifetime_miles(self.lifetime_miles)
        if self.tier != computed:
            self.tier = computed
        return self.tier


class MilesTransactionType(models.TextChoices):
    ACCRUAL = "ACCRUAL", "Flight Accrual"
    REDEMPTION = "REDEMPTION", "Booking Redemption"
    BONUS = "BONUS", "Tier / Promotional Bonus"
    REFUND = "REFUND", "Booking Expiry / Cancellation Refund"
    REVERSAL = "REVERSAL", "Flight Cancellation Accrual Reversal"


class MilesTransaction(models.Model):
    """Immutable audit ledger of every loyalty miles credit or redemption."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    account = models.ForeignKey(
        LoyaltyAccount, on_delete=models.PROTECT, related_name="transactions"
    )
    tx_type = models.CharField(max_length=20, choices=MilesTransactionType.choices, db_index=True)
    miles = models.IntegerField()
    booking = models.ForeignKey(
        Booking,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="miles_transactions",
    )
    description = models.CharField(max_length=255)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["booking", "tx_type"],
                condition=models.Q(
                    booking__isnull=False,
                    tx_type__in=[MilesTransactionType.ACCRUAL, MilesTransactionType.REFUND],
                ),
                name="uq_miles_tx_booking_accrual_refund",
            ),
        ]

    def __str__(self) -> str:
        sign = "+" if self.miles >= 0 else ""
        return f"{self.tx_type} {sign}{self.miles} mi"
