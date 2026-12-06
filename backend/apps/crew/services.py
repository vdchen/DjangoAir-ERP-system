from datetime import timedelta
from http import HTTPStatus

from django.db import transaction

from apps.flights.models import Flight, FlightStatus
from apps.integrations.events import publish_domain_event
from apps.integrations.exceptions import DomainError, get_or_not_found

from .models import PILOT_ROLES, CrewMember, CrewRole, FlightCrewAssignment

MINIMUM_CREW_REST_HOURS = 10


class CrewSchedulingError(DomainError):
    def __init__(self, detail: str, *, status_code: int = int(HTTPStatus.BAD_REQUEST)):
        super().__init__(detail, status_code=status_code)


def get_flight_crew_readiness(flight: Flight) -> dict:
    """Summarize flight deck readiness (requires >= 1 Captain and >= 1 First Officer)."""
    assignments = list(flight.crew_assignments.all())
    roles = [a.assigned_role for a in assignments]
    has_captain = CrewRole.CAPTAIN in roles
    has_first_officer = CrewRole.FIRST_OFFICER in roles
    return {
        "ready": has_captain and has_first_officer,
        "has_captain": has_captain,
        "has_first_officer": has_first_officer,
        "total_assigned": len(assignments),
    }


@transaction.atomic
def assign_crew_to_flight(
    *,
    flight_id,
    crew_member_id,
    assigned_role: str | None = None,
) -> FlightCrewAssignment:
    """Assign a CrewMember to a Flight after validating status, aircraft type rating, and rest hours."""
    flight = get_or_not_found(
        Flight.objects.select_for_update(of=("self",)).select_related("airplane", "origin", "destination"),
        detail="Flight not found.",
        pk=flight_id,
    )
    crew_member = get_or_not_found(
        CrewMember.objects.select_for_update(of=("self",)),
        detail="Crew member not found.",
        pk=crew_member_id,
    )

    if flight.status in (FlightStatus.CANCELLED, FlightStatus.DEPARTED):
        raise CrewSchedulingError(
            f"Cannot assign crew to a {flight.status.lower()} flight.",
            status_code=int(HTTPStatus.BAD_REQUEST),
        )

    if not crew_member.is_active:
        raise CrewSchedulingError(
            f"Crew member {crew_member.employee_code} is inactive.",
            status_code=int(HTTPStatus.BAD_REQUEST),
        )

    effective_role = assigned_role or crew_member.role

    if FlightCrewAssignment.objects.filter(flight=flight, crew_member=crew_member).exists():
        raise CrewSchedulingError(
            f"{crew_member.full_name} is already assigned to flight {flight.flight_number}.",
            status_code=int(HTTPStatus.CONFLICT),
        )

    # SEC-7: Pilots must hold a pilot role AND explicit aircraft type-rating (never allow unrated/cabin crew as Captain)
    if effective_role in PILOT_ROLES:
        if crew_member.role not in PILOT_ROLES:
            raise CrewSchedulingError(
                f"{crew_member.full_name} ({crew_member.role}) is not qualified for flight deck role {effective_role}.",
                status_code=int(HTTPStatus.BAD_REQUEST),
            )
        rated_models = {str(m).strip().lower() for m in (crew_member.qualified_models or []) if str(m).strip()}
        if not rated_models or flight.airplane.model_name.strip().lower() not in rated_models:
            raise CrewSchedulingError(
                f"{crew_member.full_name} is not type-rated for {flight.airplane.model_name}.",
                status_code=int(HTTPStatus.BAD_REQUEST),
            )

    # Duty-time overlap & minimum 10-hour rest validation across scheduled, boarding, and airborne flights
    rest_delta = timedelta(hours=MINIMUM_CREW_REST_HOURS)
    active_assignments = (
        FlightCrewAssignment.objects.filter(
            crew_member=crew_member,
            flight__status__in=[
                FlightStatus.SCHEDULED,
                FlightStatus.BOARDING,
                FlightStatus.DEPARTED,
            ],
        )
        .exclude(flight=flight)
        .select_related("flight")
    )
    for existing in active_assignments:
        other = existing.flight
        if (
            other.departure_time - rest_delta < flight.arrival_time
            and other.arrival_time + rest_delta > flight.departure_time
        ):
            raise CrewSchedulingError(
                f"Duty conflict: {crew_member.full_name} violates overlap or "
                f"{MINIMUM_CREW_REST_HOURS}h minimum rest with flight {other.flight_number}.",
                status_code=int(HTTPStatus.CONFLICT),
            )

    assignment = FlightCrewAssignment.objects.create(
        flight=flight,
        crew_member=crew_member,
        assigned_role=effective_role,
    )
    publish_domain_event(
        "crew.assigned",
        {
            "flight_id": str(flight.id),
            "flight_number": flight.flight_number,
            "employee_code": crew_member.employee_code,
            "assigned_role": effective_role,
        },
    )
    return assignment
