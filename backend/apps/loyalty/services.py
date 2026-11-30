from decimal import Decimal

from django.db import transaction
from rest_framework.exceptions import ValidationError

from apps.accounts.models import CustomerProfile, User
from apps.bookings.models import Booking

from .models import (
    MAX_REDEMPTION_SUBTOTAL_RATIO,
    MILES_PER_DOLLAR_REDEEM,
    TIER_RANK,
    LoyaltyAccount,
    MilesTransaction,
    MilesTransactionType,
    get_tier_multiplier,
)


def get_or_create_loyalty_account(user: User) -> LoyaltyAccount:
    """Return or lazily provision a LoyaltyAccount linked to the user's CustomerProfile."""
    profile, _ = CustomerProfile.objects.get_or_create(user=user)
    account, _ = LoyaltyAccount.objects.get_or_create(customer_profile=profile)
    return account


def user_meets_loyalty_tier(user: User | None, min_tier: str) -> bool:
    """Verify whether a user holds at least the required minimum LoyaltyTier."""
    if not min_tier:
        return True
    required_rank = TIER_RANK.get(min_tier.upper(), 0)
    if user is None or not user.is_authenticated:
        return required_rank == 0
    account = get_or_create_loyalty_account(user)
    return TIER_RANK.get(account.tier, 0) >= required_rank


@transaction.atomic
def redeem_miles_for_booking(
    *,
    user: User,
    booking: Booking,
    miles_to_redeem: int,
    subtotal_after_promo: Decimal,
) -> Decimal:
    """Atomically debit loyalty miles (100 mi = $1.00, capped at 50% of subtotal) for a booking."""
    if miles_to_redeem <= 0:
        return Decimal("0.00")

    profile, _ = CustomerProfile.objects.get_or_create(user=user)
    account, _ = LoyaltyAccount.objects.select_for_update().get_or_create(customer_profile=profile)

    if miles_to_redeem > account.miles_balance:
        raise ValidationError(
            {
                "redeem_miles": (
                    f"Insufficient loyalty miles. Available: {account.miles_balance:,} miles."
                )
            }
        )

    discount_value = (Decimal(miles_to_redeem) / Decimal(MILES_PER_DOLLAR_REDEEM)).quantize(
        Decimal("0.01")
    )
    max_allowed = (subtotal_after_promo * MAX_REDEMPTION_SUBTOTAL_RATIO).quantize(Decimal("0.01"))
    if discount_value > max_allowed:
        max_miles = int(max_allowed * MILES_PER_DOLLAR_REDEEM)
        raise ValidationError(
            {
                "redeem_miles": (
                    f"Loyalty miles redemption cannot exceed 50% of booking subtotal "
                    f"(max {max_miles:,} miles / ${max_allowed})."
                )
            }
        )

    account.miles_balance -= miles_to_redeem
    account.save(update_fields=["miles_balance", "updated_at"])

    from apps.integrations.metrics import LOYALTY_MILES_TOTAL

    MilesTransaction.objects.create(
        account=account,
        tx_type=MilesTransactionType.REDEMPTION,
        miles=-miles_to_redeem,
        booking=booking,
        description=f"Redeemed {miles_to_redeem:,} miles (${discount_value}) on {booking.booking_reference}",
    )
    LOYALTY_MILES_TOTAL.labels(tx_type=MilesTransactionType.REDEMPTION).inc(miles_to_redeem)
    return discount_value


@transaction.atomic
def accrue_miles_for_paid_booking(booking: Booking) -> int:
    """Idempotently credit frequent-flyer miles when a booking transitions to PAID."""
    if booking.total_amount <= Decimal("0.00"):
        return 0

    if MilesTransaction.objects.filter(
        booking=booking, tx_type=MilesTransactionType.ACCRUAL
    ).exists():
        return 0

    profile, _ = CustomerProfile.objects.get_or_create(user=booking.user)
    account, _ = LoyaltyAccount.objects.select_for_update().get_or_create(customer_profile=profile)

    multiplier = get_tier_multiplier(account.tier)
    earned_miles = int((booking.total_amount * Decimal("10") * multiplier).quantize(Decimal("1")))
    if earned_miles <= 0:
        return 0

    account.miles_balance += earned_miles
    account.lifetime_miles += earned_miles
    account.sync_tier()
    account.save(update_fields=["miles_balance", "lifetime_miles", "tier", "updated_at"])

    from apps.integrations.metrics import LOYALTY_MILES_TOTAL

    MilesTransaction.objects.create(
        account=account,
        tx_type=MilesTransactionType.ACCRUAL,
        miles=earned_miles,
        booking=booking,
        description=f"Earned {earned_miles:,} miles ({multiplier}x {account.tier}) for {booking.booking_reference}",
    )
    LOYALTY_MILES_TOTAL.labels(tx_type=MilesTransactionType.ACCRUAL).inc(earned_miles)
    return earned_miles
