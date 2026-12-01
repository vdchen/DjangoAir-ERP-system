from rest_framework import serializers

from .models import ConsentRecord, ConsentType, DataSubjectRequest


class ConsentRecordSerializer(serializers.ModelSerializer):
    class Meta:
        model = ConsentRecord
        fields = [
            "id",
            "consent_type",
            "policy_version",
            "granted",
            "recorded_at",
        ]
        read_only_fields = ["id", "recorded_at"]


class ConsentUpdateInputSerializer(serializers.Serializer):
    consent_type = serializers.ChoiceField(choices=ConsentType.choices)
    granted = serializers.BooleanField()
    policy_version = serializers.CharField(max_length=32, required=False, default="2026.1")


class ErasureRequestInputSerializer(serializers.Serializer):
    confirm_email = serializers.EmailField()


class DataSubjectRequestSerializer(serializers.ModelSerializer):
    class Meta:
        model = DataSubjectRequest
        fields = [
            "id",
            "request_type",
            "status",
            "requested_at",
            "completed_at",
            "audit_summary",
        ]
