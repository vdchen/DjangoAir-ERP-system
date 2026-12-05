from django.shortcuts import get_object_or_404
from rest_framework import generics, status
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.permissions import IsCheckInManagerOrAbove, IsSupervisor
from apps.flights.models import Flight
from apps.integrations.pagination import OptionalPageNumberPagination

from .models import CrewMember, FlightCrewAssignment
from .serializers import (
    AssignCrewInputSerializer,
    CrewMemberSerializer,
    FlightCrewAssignmentSerializer,
)
from .services import CrewSchedulingError, assign_crew_to_flight, get_flight_crew_readiness


class StaffCrewListCreateView(generics.ListCreateAPIView):
    queryset = CrewMember.objects.all()
    serializer_class = CrewMemberSerializer
    pagination_class = OptionalPageNumberPagination

    def get_permissions(self):
        if self.request.method == "GET":
            return [IsCheckInManagerOrAbove()]
        return [IsSupervisor()]


class StaffCrewDetailView(generics.RetrieveUpdateDestroyAPIView):
    queryset = CrewMember.objects.all()
    serializer_class = CrewMemberSerializer
    permission_classes = [IsSupervisor]


class StaffFlightCrewView(APIView):
    """List or assign flight deck & cabin crew for a specific flight."""

    def get_permissions(self):
        if self.request.method == "GET":
            return [IsCheckInManagerOrAbove()]
        return [IsSupervisor()]

    def get(self, request, flight_id):
        flight = get_object_or_404(
            Flight.objects.prefetch_related("crew_assignments__crew_member"),
            pk=flight_id,
        )
        return Response(
            {
                "flight_id": str(flight.id),
                "flight_number": flight.flight_number,
                "readiness": get_flight_crew_readiness(flight),
                "assignments": FlightCrewAssignmentSerializer(
                    flight.crew_assignments.all(), many=True
                ).data,
            }
        )

    def post(self, request, flight_id):
        serializer = AssignCrewInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            assignment = assign_crew_to_flight(
                flight_id=flight_id,
                crew_member_id=serializer.validated_data["crew_member_id"],
                assigned_role=serializer.validated_data.get("assigned_role") or None,
            )
        except CrewSchedulingError as exc:
            return Response({"detail": exc.detail}, status=exc.status_code)

        assignment = FlightCrewAssignment.objects.select_related("flight", "crew_member").get(
            pk=assignment.pk
        )
        return Response(
            FlightCrewAssignmentSerializer(assignment).data,
            status=status.HTTP_201_CREATED,
        )


class StaffFlightCrewAssignmentDeleteView(APIView):
    permission_classes = [IsSupervisor]

    def delete(self, request, flight_id, assignment_id):
        assignment = get_object_or_404(
            FlightCrewAssignment, pk=assignment_id, flight_id=flight_id
        )
        assignment.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)
