from rest_framework import serializers

from .models import CrewMember, CrewRole, FlightCrewAssignment


class CrewMemberSerializer(serializers.ModelSerializer):
    full_name = serializers.CharField(read_only=True)

    class Meta:
        model = CrewMember
        fields = [
            "id",
            "employee_code",
            "first_name",
            "last_name",
            "full_name",
            "role",
            "license_number",
            "qualified_models",
            "is_active",
            "created_at",
        ]
        read_only_fields = ["id", "created_at"]


class FlightCrewAssignmentSerializer(serializers.ModelSerializer):
    crew_member = CrewMemberSerializer(read_only=True)
    flight_number = serializers.CharField(source="flight.flight_number", read_only=True)

    class Meta:
        model = FlightCrewAssignment
        fields = [
            "id",
            "flight",
            "flight_number",
            "crew_member",
            "assigned_role",
            "assigned_at",
        ]


class AssignCrewInputSerializer(serializers.Serializer):
    crew_member_id = serializers.UUIDField()
    assigned_role = serializers.ChoiceField(choices=CrewRole.choices, required=False, allow_null=True)
