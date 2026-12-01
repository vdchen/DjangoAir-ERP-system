from rest_framework import serializers

from apps.fleet.models import AirplaneOperationalStatus

from .models import MaintenanceCheckType, MaintenanceLog, MaintenanceSeverity, MaintenanceStatus


class MaintenanceLogSerializer(serializers.ModelSerializer):
    airplane_registration = serializers.CharField(
        source="airplane.registration_number", read_only=True
    )
    airplane_model = serializers.CharField(source="airplane.model_name", read_only=True)
    airplane_status = serializers.CharField(source="airplane.operational_status", read_only=True)
    logged_by_email = serializers.EmailField(
        source="logged_by.email", read_only=True, default=None
    )

    class Meta:
        model = MaintenanceLog
        fields = [
            "id",
            "airplane",
            "airplane_registration",
            "airplane_model",
            "airplane_status",
            "check_type",
            "severity",
            "status",
            "description",
            "logged_by_email",
            "started_at",
            "completed_at",
            "created_at",
        ]


class MaintenanceLogCreateSerializer(serializers.Serializer):
    airplane_id = serializers.UUIDField()
    check_type = serializers.ChoiceField(
        choices=MaintenanceCheckType.choices, default=MaintenanceCheckType.A_CHECK
    )
    severity = serializers.ChoiceField(
        choices=MaintenanceSeverity.choices, default=MaintenanceSeverity.ROUTINE
    )
    status = serializers.ChoiceField(
        choices=MaintenanceStatus.choices, default=MaintenanceStatus.IN_PROGRESS
    )
    description = serializers.CharField(min_length=3, max_length=2000)


class AirplaneStatusUpdateSerializer(serializers.Serializer):
    operational_status = serializers.ChoiceField(choices=AirplaneOperationalStatus.choices)
