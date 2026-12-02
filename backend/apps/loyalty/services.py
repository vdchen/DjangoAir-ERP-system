from decimal import Decimal

from django.db import transaction

from apps.accounts.models import CustomerProfile, User
from apps.bookings.models import Booking
from apps.integrations.exceptions import DomainValidationError as ValidationError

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
    """Verify whether an authenticated user holds at least the required minimum LoyaltyTier."""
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
    account, _ = LoyaltyAccount.objects.select_for_update(of=("self",)).get_or_create(
        customer_profile=profile
    )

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

    profile, _ = CustomerProfile.objects.get_or_create(user=booking.user)
    account, _ = LoyaltyAccount.objects.select_for_update(of=("self",)).get_or_create(
        customer_profile=profile
    )

    # Check idempotency AFTER acquiring the LoyaltyAccount row lock (eliminates double-accrual race)
    if MilesTransaction.objects.filter(
        booking=booking, tx_type=MilesTransactionType.ACCRUAL
    ).exists():
        return 0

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


@transaction.atomic
def refund_redeemed_miles_for_booking(booking: Booking) -> int:
    """Idempotently restore redeemed miles when an unpaid or cancelled booking is voided."""
    if not booking.miles_redeemed or booking.miles_redeemed <= 0:
        return 0

    profile, _ = CustomerProfile.objects.get_or_create(user=booking.user)
    account, _ = LoyaltyAccount.objects.select_for_update(of=("self",)).get_or_create(
        customer_profile=profile
    )

    if MilesTransaction.objects.filter(
        booking=booking, tx_type=MilesTransactionType.REFUND
    ).exists():
        return 0

    refund_miles = int(booking.miles_redeemed)
    account.miles_balance += refund_miles
    account.save(update_fields=["miles_balance", "updated_at"])

    from apps.integrations.metrics import LOYALTY_MILES_TOTAL

    MilesTransaction.objects.create(
        account=account,
        tx_type=MilesTransactionType.REFUND,
        miles=refund_miles,
        booking=booking,
        description=f"Refunded {refund_miles:,} redeemed miles for cancelled/expired {booking.booking_reference}",
    )
    LOYALTY_MILES_TOTAL.labels(tx_type=MilesTransactionType.REFUND).inc(refund_miles)
    return refund_miles


@transaction.atomic
def reverse_accrued_miles_for_booking(
    booking: Booking, *, proportion: Decimal = Decimal("1.00")
) -> int:
    """Proportionally reverse accrued miles when a flight leg or full booking is cancelled."""
    proportion = max(Decimal("0.00"), min(Decimal(proportion), Decimal("1.00")))
    if proportion <= Decimal("0.00"):
        return 0

    profile, _ = CustomerProfile.objects.get_or_create(user=booking.user)
    account, _ = LoyaltyAccount.objects.select_for_update(of=("self",)).get_or_create(
        customer_profile=profile
    )

    accrual = MilesTransaction.objects.filter(
        booking=booking, tx_type=MilesTransactionType.ACCRUAL
    ).first()
    if not accrual or accrual.miles <= 0:
        return 0

    already_reversed = sum(
        abs(m)
        for m in MilesTransaction.objects.filter(
            booking=booking, tx_type=MilesTransactionType.REVERSAL
        ).values_list("miles", flat=True)
    )
    remaining_reversible = max(accrual.miles - already_reversed, 0)
    if remaining_reversible <= 0:
        return 0

    target_reversal = min(
        int((Decimal(accrual.miles) * proportion).quantize(Decimal("1"))),
        remaining_reversible,
    )
    if target_reversal <= 0:
        return 0

    account.miles_balance = max(account.miles_balance - target_reversal, 0)
    account.lifetime_miles = max(account.lifetime_miles - target_reversal, 0)
    account.sync_tier()
    account.save(update_fields=["miles_balance", "lifetime_miles", "tier", "updated_at"])

    MilesTransaction.objects.create(
        account=account,
        tx_type=MilesTransactionType.REVERSAL,
        miles=-target_reversal,
        booking=booking,
        description=f"Reversed {target_reversal:,} accrued miles for cancelled flight on {booking.booking_reference}",
    )
    return target_reversal
