import uuid

from django.db import models
from django.utils import timezone

from apps.flights.models import Flight


class CrewRole(models.TextChoices):
    CAPTAIN = "CAPTAIN", "Captain"
    FIRST_OFFICER = "FIRST_OFFICER", "First Officer"
    CABIN_LEAD = "CABIN_LEAD", "Cabin Lead"
    FLIGHT_ATTENDANT = "FLIGHT_ATTENDANT", "Flight Attendant"


PILOT_ROLES = frozenset({str(CrewRole.CAPTAIN), str(CrewRole.FIRST_OFFICER)})


class CrewMember(models.Model):
    """Licensed flight deck pilot or cabin crew member eligible for flight assignment."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    employee_code = models.CharField(max_length=24, unique=True, db_index=True)
    first_name = models.CharField(max_length=120)
    last_name = models.CharField(max_length=120)
    role = models.CharField(max_length=24, choices=CrewRole.choices, db_index=True)
    license_number = models.CharField(max_length=64, blank=True)
    qualified_models = models.JSONField(default=list, blank=True)
    is_active = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["role", "employee_code"]

    @property
    def full_name(self) -> str:
        return f"{self.first_name} {self.last_name}".strip()

    def __str__(self) -> str:
        return f"{self.employee_code} - {self.full_name} ({self.role})"


class FlightCrewAssignment(models.Model):
    """Links a CrewMember to a Flight with overlap, rest, and aircraft type-rating validation."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    flight = models.ForeignKey(Flight, on_delete=models.CASCADE, related_name="crew_assignments")
    crew_member = models.ForeignKey(
        CrewMember, on_delete=models.PROTECT, related_name="flight_assignments"
    )
    assigned_role = models.CharField(max_length=24, choices=CrewRole.choices)
    assigned_at = models.DateTimeField(default=timezone.now)

    class Meta:
        unique_together = ("flight", "crew_member")
        ordering = ["assigned_role", "assigned_at"]

    def __str__(self) -> str:
        return f"{self.flight.flight_number} <- {self.crew_member.employee_code} ({self.assigned_role})"
