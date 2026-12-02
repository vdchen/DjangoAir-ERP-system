from decimal import Decimal

from django.conf import settings
from rest_framework import serializers

from .models import Payment, PaymentPurpose


def _forbid_raw_card_fields_when_stripe_or_prod(attrs: dict) -> None:
    """PCI-DSS C-5: Reject raw PAN (card_number) or CVV whenever Stripe or prod is active."""
    provider = getattr(settings, "PAYMENT_PROVIDER", "emulated").strip().lower()
    app_env = getattr(settings, "APP_ENV", "dev").strip().lower()
    if provider == "stripe" or app_env == "prod":
        raw_card = (attrs.get("card_number") or "").strip()
        raw_cvv = (attrs.get("cvv") or "").strip()
        if raw_card and not raw_card.startswith("pm_"):
            raise serializers.ValidationError(
                {
                    "card_number": (
                        "Raw card numbers are forbidden in Stripe/production mode. "
                        "Use Stripe Elements (payment_method_id or payment_intent_id)."
                    )
                }
            )
        if raw_cvv:
            raise serializers.ValidationError(
                {
                    "cvv": (
                        "Raw CVV codes are forbidden in Stripe/production mode. "
                        "Tokenize cards directly via Stripe Elements."
                    )
                }
            )


class PaymentSerializer(serializers.ModelSerializer):
    booking_reference = serializers.CharField(
        source="booking.booking_reference", read_only=True, default=None
    )

    class Meta:
        model = Payment
        fields = [
            "id",
            "booking_reference",
            "purpose",
            "transaction_id",
            "provider",
            "amount",
            "currency",
            "status",
            "card_last4",
            "invoice_number",
            "failure_reason",
            "paid_at",
            "created_at",
        ]


class PaymentIntentCreateSerializer(serializers.Serializer):
    booking_reference = serializers.CharField(max_length=24, required=False, allow_blank=True)
    purpose = serializers.ChoiceField(
        choices=PaymentPurpose.choices, required=False, default=PaymentPurpose.BOOKING
    )
    amount = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        min_value=Decimal("1.00"),
        max_value=Decimal("10000.00"),
        required=False,
        allow_null=True,
    )


class PaymentChargeInputSerializer(serializers.Serializer):
    booking_reference = serializers.CharField(max_length=24)
    payment_method = serializers.ChoiceField(choices=["CARD", "BALANCE"], default="CARD")
    payment_method_id = serializers.CharField(max_length=128, required=False, allow_blank=True, default="")
    payment_intent_id = serializers.CharField(max_length=128, required=False, allow_blank=True, default="")
    card_number = serializers.CharField(required=False, allow_blank=True, default="")
    exp_month = serializers.IntegerField(required=False, default=12)
    exp_year = serializers.IntegerField(required=False, default=2030)
    cvv = serializers.CharField(required=False, allow_blank=True, default="")
    cardholder_name = serializers.CharField(required=False, allow_blank=True, default="")

    def validate(self, attrs: dict) -> dict:
        if attrs.get("payment_method") == "CARD":
            _forbid_raw_card_fields_when_stripe_or_prod(attrs)
        return attrs


class BalanceTopUpSerializer(serializers.Serializer):
    amount = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        min_value=Decimal("1.00"),
        max_value=Decimal("10000.00"),
    )
    payment_method_id = serializers.CharField(max_length=128, required=False, allow_blank=True, default="")
    payment_intent_id = serializers.CharField(max_length=128, required=False, allow_blank=True, default="")
    card_number = serializers.CharField(required=False, allow_blank=True, default="")
    exp_month = serializers.IntegerField(required=False, default=12)
    exp_year = serializers.IntegerField(required=False, default=2030)
    cvv = serializers.CharField(required=False, allow_blank=True, default="")

    def validate(self, attrs: dict) -> dict:
        _forbid_raw_card_fields_when_stripe_or_prod(attrs)
        provider = getattr(settings, "PAYMENT_PROVIDER", "emulated").strip().lower()
        if provider == "emulated":
            if not attrs.get("card_number") or not attrs.get("cvv"):
                raise serializers.ValidationError(
                    {"card_number": "Card number and CVV are required in emulated payment mode."}
                )
        else:
            if not attrs.get("payment_method_id") and not attrs.get("payment_intent_id"):
                raise serializers.ValidationError(
                    {
                        "payment_method_id": (
                            "Stripe payment_method_id (pm_*) or payment_intent_id (pi_*) is required."
                        )
                    }
                )
        return attrs
