from rest_framework import serializers

from .models import (
    MILES_PER_DOLLAR_REDEEM,
    LoyaltyAccount,
    MilesTransaction,
    get_next_tier_progress,
    get_tier_multiplier,
)


class MilesTransactionSerializer(serializers.ModelSerializer):
    booking_reference = serializers.CharField(
        source="booking.booking_reference", read_only=True, default=None
    )

    class Meta:
        model = MilesTransaction
        fields = [
            "id",
            "tx_type",
            "miles",
            "booking_reference",
            "description",
            "created_at",
        ]


class LoyaltyAccountSerializer(serializers.ModelSerializer):
    earn_multiplier = serializers.SerializerMethodField()
    next_tier = serializers.SerializerMethodField()
    miles_to_next_tier = serializers.SerializerMethodField()
    miles_per_dollar_redeem = serializers.SerializerMethodField()
    recent_transactions = serializers.SerializerMethodField()

    class Meta:
        model = LoyaltyAccount
        fields = [
            "id",
            "tier",
            "miles_balance",
            "lifetime_miles",
            "earn_multiplier",
            "next_tier",
            "miles_to_next_tier",
            "miles_per_dollar_redeem",
            "recent_transactions",
            "updated_at",
        ]

    def get_earn_multiplier(self, obj: LoyaltyAccount) -> str:
        return str(get_tier_multiplier(obj.tier))

    def get_next_tier(self, obj: LoyaltyAccount) -> str | None:
        next_tier, _ = get_next_tier_progress(obj.tier, obj.lifetime_miles)
        return next_tier

    def get_miles_to_next_tier(self, obj: LoyaltyAccount) -> int:
        _, remaining = get_next_tier_progress(obj.tier, obj.lifetime_miles)
        return remaining

    def get_miles_per_dollar_redeem(self, _obj: LoyaltyAccount) -> int:
        return MILES_PER_DOLLAR_REDEEM

    def get_recent_transactions(self, obj: LoyaltyAccount):
        txs = obj.transactions.select_related("booking").all()[:10]
        return MilesTransactionSerializer(txs, many=True).data
