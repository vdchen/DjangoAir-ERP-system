from decimal import Decimal

from django.utils import timezone

from apps.accounts.models import User, UserRole
from apps.bookings.models import BookingStatus, DisruptionResolution, Ticket, TicketStatus
from apps.flights.models import Flight, FlightStatus
from apps.payments.models import PaymentStatus

from .models import ProposalStatus, RebookingProposal
from .rag import get_policy_kb

# OpenAI / Gemini compatible JSON-schema declarations for read-only Copilot tools.
# Security invariant (C-2): NONE of these tools mutate bookings/balances, and NONE accept
# LLM-supplied fares, routes, cabin classes, or fee-waiver booleans — everything is computed
# strictly from server-side PostgreSQL state for the authenticated passenger's ticket.
COPILOT_TOOL_SCHEMAS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "lookup_passenger_tickets",
            "description": (
                "Inspect the authenticated passenger's eligible tickets, flight statuses "
                "(including DISRUPTED/CANCELLED), routes, cabin classes, and base fares."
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
                "Find scheduled DjangoAir flights on the same route and same cabin class "
                "for an eligible ticket_code. Fares and involuntary waivers are computed server-side."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "ticket_code": {
                        "type": "string",
                        "description": "The passenger's ticket code to find alternatives for.",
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
    """Return `(is_eligible, is_involuntary, reason)` for a ticket under strict airline rules.

    - Already-refunded tickets are PERMANENTLY ineligible for complimentary rebooking (zero double-dip).
    - Already-rebooked tickets (or tickets with a CONFIRMED RebookingProposal) cannot be rebooked again.
    - Involuntary `$0` waiver applies ONLY to `DISRUPTED` paid tickets on a `CANCELLED` flight awaiting choice.
    - Voluntary changes apply ONLY to active `PAID`/`CHECKED_IN` tickets on `SCHEDULED` flights.
    """
    if (
        ticket.disruption_resolution == DisruptionResolution.REFUNDED
        or ticket.refunded_amount > Decimal("0.00")
    ):
        return (
            False,
            False,
            "This ticket has already been refunded and is not eligible for complimentary rebooking. "
            "You may purchase a new flight instead.",
        )

    if (
        ticket.disruption_resolution == DisruptionResolution.REBOOKED
        or ticket.rebooked_to_booking_id is not None
        or RebookingProposal.objects.filter(
            original_ticket=ticket, status=ProposalStatus.CONFIRMED
        ).exists()
    ):
        return False, False, "This ticket has already been rebooked."

    if ticket.status == TicketStatus.BOARDED:
        return False, False, "Boarded tickets cannot be rebooked."

    # Involuntary disruption: ticket is DISRUPTED on a CANCELLED flight, paid, and NOT refunded
    if ticket.flight.status == FlightStatus.CANCELLED:
        if ticket.status != TicketStatus.DISRUPTED:
            return (
                False,
                False,
                "This cancelled-flight ticket is not in DISRUPTED passenger-choice status "
                "(it may already have been refunded or was never paid).",
            )
        was_paid = ticket.booking.payments.filter(
            status__in=[PaymentStatus.SUCCEEDED, PaymentStatus.PARTIALLY_REFUNDED]
        ).exists()
        if not was_paid:
            return False, False, "Unpaid bookings on cancelled flights are not eligible for rebooking."
        return True, True, ""

    # Voluntary change: booking MUST be PAID or PARTIALLY_CANCELLED and ticket active on SCHEDULED flight
    if ticket.booking.status not in (BookingStatus.PAID, BookingStatus.PARTIALLY_CANCELLED):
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


def inspect_ticket_ineligibility(user: User, ticket_code: str | None = None) -> str | None:
    """Return a clear explanation if the user has a ticket that is ineligible (e.g., already refunded)."""
    qs = _authorized_tickets_queryset(user).order_by("-flight__departure_time")
    if ticket_code:
        t = qs.filter(ticket_code=ticket_code.strip().upper()).first()
        if t is None:
            return None
        eligible, _inv, reason = classify_ticket_rebooking_eligibility(t)
        return None if eligible else reason

    # If user has no eligible tickets, surface the reason on their most recent ticket (e.g. refunded)
    latest = qs.first()
    if latest is None:
        return None
    eligible, _inv, reason = classify_ticket_rebooking_eligibility(latest)
    return None if eligible else reason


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
                "disruption_resolution": t.disruption_resolution,
                "refunded_amount": str(t.refunded_amount),
                "rebooked_to_booking_id": str(t.rebooked_to_booking_id) if t.rebooked_to_booking_id else None,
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

    from apps.fleet.models import AirplaneOperationalStatus

    qs = (
        Flight.objects.select_related("origin", "destination", "airplane")
        .prefetch_related("airplane__seat_configs__seat_type")
        .filter(
            status=FlightStatus.SCHEDULED,
            origin_id=ticket.flight.origin_id,
            destination_id=ticket.flight.destination_id,
            departure_time__gte=timezone.now(),
        )
        .exclude(airplane__operational_status=AirplaneOperationalStatus.GROUNDED)
        .exclude(pk=ticket.flight_id)
        .order_by("departure_time")
    )

    flights = Flight.attach_booked_counts(list(qs[:10]))
    orig_fare = ticket.base_fare
    target_seat_code = ticket.seat_type.code.upper()
    candidates: list[dict] = []

    for flight in flights:
        avail_list = flight.seat_availability()
        # Same-cabin invariant: NEVER silently upgrade to Business/First at $0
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
