from django.conf import settings
from rest_framework import serializers

from .models import OutboxEvent, WebhookDelivery, WebhookSubscription
from .ssrf import SSRFBlockedError, validate_webhook_url


class WebhookSubscriptionSerializer(serializers.ModelSerializer):
    class Meta:
        model = WebhookSubscription
        fields = ["id", "name", "target_url", "secret", "events", "is_active", "created_at"]
        read_only_fields = ["id", "created_at"]
        extra_kwargs = {"secret": {"write_only": True}}

    def validate_target_url(self, value: str) -> str:
        try:
            validate_webhook_url(
                value,
                resolve_dns=not bool(getattr(settings, "WEBHOOK_ALLOW_PRIVATE_URLS", False)),
            )
        except SSRFBlockedError as exc:
            raise serializers.ValidationError(str(exc)) from exc
        return value


class WebhookDeliverySerializer(serializers.ModelSerializer):
    subscription_name = serializers.CharField(source="subscription.name", read_only=True)

    class Meta:
        model = WebhookDelivery
        fields = [
            "id",
            "subscription",
            "subscription_name",
            "event_type",
            "payload",
            "response_status",
            "response_body",
            "success",
            "delivered_at",
        ]


class OutboxEventSerializer(serializers.ModelSerializer):
    class Meta:
        model = OutboxEvent
        fields = [
            "id",
            "event_type",
            "payload",
            "status",
            "attempts",
            "max_attempts",
            "last_error",
            "created_at",
            "published_at",
        ]
