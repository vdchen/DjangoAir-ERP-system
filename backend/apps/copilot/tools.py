from decimal import Decimal

from django.utils import timezone

from apps.accounts.models import User, UserRole
from apps.bookings.models import BookingStatus, Ticket, TicketStatus
from apps.flights.models import Flight, FlightStatus
from apps.payments.models import PaymentStatus

from .models import ProposalStatus, RebookingProposal
from .rag import get_policy_kb

# OpenAI / Gemini compatible JSON-schema declarations for read-only Copilot tools.
# Security invariants (C-2):
# - NONE of these tools mutate bookings, tickets, or balances.
# - find_alternative_flights accepts ONLY ticket_code; route, cabin, original fare, and
#   involuntary waiver eligibility are derived 100% server-side from PostgreSQL.
COPILOT_TOOL_SCHEMAS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "lookup_passenger_tickets",
            "description": (
                "Inspect the authenticated passenger's eligible paid/disrupted tickets, "
                "flight statuses, routes, cabin classes, and base fares."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "ticket_code": {
                        "type": "string",
                        "description": "Optional specific ticket code (e.g. DA-12345678).",
                    }
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "find_alternative_flights",
            "description": (
                "Search scheduled DjangoAir flights on the exact same route and cabin class "
                "for an eligible ticket code. Fare difference and waiver status are computed server-side."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "ticket_code": {
                        "type": "string",
                        "description": "Eligible ticket code to find same-route, same-cabin alternatives for.",
                    }
                },
                "required": ["ticket_code"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_airline_policies",
            "description": (
                "Retrieve authoritative DjangoAir policy clauses (refunds, EU261/DOT disruption rights, "
                "free 72-hour rebooking waiver, baggage, seat holds, check-in deadlines)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Policy question or keywords."},
                    "top_k": {"type": "integer", "description": "Number of clauses to return (1-5)."},
                },
                "required": ["query"],
            },
        },
    },
]


def is_supervisor_user(user: User) -> bool:
    return bool(user.is_superuser or user.role == UserRole.SUPERVISOR)


def classify_ticket_rebooking_eligibility(ticket: Ticket) -> tuple[bool, bool, str]:
    """Return (eligible, is_involuntary, reason) enforcing C-1 paid-only and single-use invariants."""
    if RebookingProposal.objects.filter(
        original_ticket=ticket, status=ProposalStatus.CONFIRMED
    ).exists():
        return False, False, "This ticket has already been rebooked."

    # Involuntary disruption: flight was cancelled by airline AND the booking was actually paid/refunded
    if ticket.flight.status == FlightStatus.CANCELLED:
        was_paid = ticket.booking.payments.filter(
            status__in=[PaymentStatus.SUCCEEDED, PaymentStatus.REFUNDED]
        ).exists()
        if not was_paid:
            return False, False, "Unpaid bookings on cancelled flights are not eligible for rebooking."
        return True, True, ""

    # Voluntary change: booking MUST be PAID and ticket MUST be active (PAID or CHECKED_IN) on a SCHEDULED flight
    if ticket.booking.status != BookingStatus.PAID:
        return False, False, "Only PAID bookings are eligible for Copilot rebooking."
    if ticket.status not in (TicketStatus.PAID, TicketStatus.CHECKED_IN):
        return (
            False,
            False,
            f"Ticket in status '{ticket.status}' is not eligible for rebooking.",
        )
    if ticket.flight.status != FlightStatus.SCHEDULED:
        return False, False, "Original flight is not in a rebookable status."
    return True, False, ""


def _authorized_tickets_queryset(user: User):
    qs = Ticket.objects.select_related(
        "booking__user", "flight__origin", "flight__destination", "seat_type", "passenger"
    ).prefetch_related("booking__payments")
    # H-3: Strictly restrict cross-passenger lookup to SUPERVISOR/superuser only
    if not is_supervisor_user(user):
        qs = qs.filter(booking__user=user)
    return qs


def tool_lookup_passenger_tickets(user: User, ticket_code: str | None = None) -> list[dict]:
    qs = _authorized_tickets_queryset(user).order_by("-flight__departure_time")
    if ticket_code:
        qs = qs.filter(ticket_code=ticket_code.strip().upper())

    results = []
    for t in qs[:10]:
        eligible, involuntary, reason = classify_ticket_rebooking_eligibility(t)
        if not eligible:
            continue
        results.append(
            {
                "ticket_id": str(t.id),
                "ticket_code": t.ticket_code,
                "booking_reference": t.booking.booking_reference,
                "booking_status": t.booking.status,
                "owner_user_id": str(t.booking.user_id),
                "ticket_status": t.status,
                "flight_id": str(t.flight.id),
                "flight_number": t.flight.flight_number,
                "flight_status": t.flight.status,
                "origin": t.flight.origin.code,
                "destination": t.flight.destination.code,
                "departure_time": t.flight.departure_time.isoformat(),
                "seat_type_id": str(t.seat_type.id),
                "seat_type_code": t.seat_type.code,
                "seat_type_name": t.seat_type.name,
                "seat_number": t.seat_number,
                "base_fare": str(t.base_fare),
                "involuntary_cancellation": involuntary,
                "ineligible_reason": reason,
                "passenger_name": t.passenger.full_name,
            }
        )
    return results


def tool_find_alternative_flights_for_ticket(*, user: User, ticket_code: str) -> list[dict]:
    """Compute same-route, same-cabin alternatives strictly from server-side DB state (C-2)."""
    normalized = (ticket_code or "").strip().upper()
    if not normalized:
        return []

    ticket = _authorized_tickets_queryset(user).filter(ticket_code=normalized).first()
    if ticket is None:
        return []

    eligible, involuntary, _reason = classify_ticket_rebooking_eligibility(ticket)
    if not eligible:
        return []

    qs = (
        Flight.objects.select_related("origin", "destination", "airplane")
        .prefetch_related("airplane__seat_configs__seat_type")
        .filter(
            status=FlightStatus.SCHEDULED,
            origin_id=ticket.flight.origin_id,
            destination_id=ticket.flight.destination_id,
            departure_time__gte=timezone.now(),
        )
        .exclude(pk=ticket.flight_id)
        .order_by("departure_time")
    )

    flights = Flight.attach_booked_counts(list(qs[:10]))
    orig_fare = ticket.base_fare
    target_seat_code = ticket.seat_type.code.upper()
    candidates: list[dict] = []

    for flight in flights:
        avail_list = flight.seat_availability()
        # Same-cabin invariant (policies/disruption_and_rebooking.md): NEVER silently upgrade to Business/First at $0
        preferred = next(
            (
                s
                for s in avail_list
                if s["seat_type_code"].upper() == target_seat_code and s["available_seats"] >= 1
            ),
            None,
        )
        if preferred is None:
            continue

        new_fare = Decimal(preferred["unit_price"])
        fare_diff = (
            Decimal("0.00")
            if involuntary
            else max(new_fare - orig_fare, Decimal("0.00"))
        )
        candidates.append(
            {
                "flight_id": str(flight.id),
                "flight_number": flight.flight_number,
                "origin": flight.origin.code,
                "destination": flight.destination.code,
                "departure_time": flight.departure_time.isoformat(),
                "arrival_time": flight.arrival_time.isoformat(),
                "gate": flight.gate,
                "seat_type_id": preferred["seat_type_id"],
                "seat_type_code": preferred["seat_type_code"],
                "seat_type_name": preferred["seat_type_name"],
                "available_seats": preferred["available_seats"],
                "unit_price": preferred["unit_price"],
                "fee_waived": involuntary,
                "fare_difference": str(fare_diff.quantize(Decimal("0.01"))),
            }
        )
    return candidates[:5]


def tool_search_airline_policies(query: str, top_k: int = 3) -> list[dict]:
    bounded_k = max(1, min(int(top_k or 3), 5))
    return get_policy_kb().search(query=query, top_k=bounded_k)


def execute_copilot_tool(name: str, arguments: dict, *, user: User) -> dict:
    """Safely dispatch a read-only Copilot tool call with zero LLM authority over fares/routes/waivers."""
    if name == "lookup_passenger_tickets":
        tickets = tool_lookup_passenger_tickets(user, ticket_code=arguments.get("ticket_code"))
        return {"tickets": tickets}
    if name == "find_alternative_flights":
        # Ignore any LLM-injected origin_code / seat_type_code / original_fare / involuntary_cancellation
        alts = tool_find_alternative_flights_for_ticket(
            user=user,
            ticket_code=str(arguments.get("ticket_code", "")),
        )
        return {"alternatives": alts}
    if name == "search_airline_policies":
        clauses = tool_search_airline_policies(
            query=str(arguments.get("query", "")),
            top_k=int(arguments.get("top_k", 3) or 3),
        )
        return {"citations": clauses}
    return {"error": f"Unknown tool: {name}"}
