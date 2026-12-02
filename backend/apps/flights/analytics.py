from datetime import timedelta
from decimal import Decimal

from django.db.models import Case, Count, DecimalField, F, Q, Sum, When
from django.utils import timezone

from apps.bookings.models import Booking, BookingStatus, Ticket, TicketOption, TicketStatus
from apps.crew.models import CrewRole, FlightCrewAssignment
from apps.fleet.models import Airplane, AirplaneOperationalStatus
from apps.payments.models import Payment, PaymentStatus

from .models import Flight, FlightStatus

PAID_TICKET_STATUSES = (TicketStatus.PAID, TicketStatus.CHECKED_IN, TicketStatus.BOARDED)


def compute_supervisor_analytics(*, days: int = 30) -> dict:
    """Compute Supervisor KPI, revenue per route, load factor, luggage/ancillary, and fleet ops metrics."""
    window_days = max(1, min(days, 365))
    since = timezone.now() - timedelta(days=window_days)

    # 1. Booking & cancellation metrics
    bookings_qs = Booking.objects.filter(created_at__gte=since)
    booking_counts = bookings_qs.aggregate(
        total=Count("id"),
        paid=Count(
            "id",
            filter=Q(status__in=[BookingStatus.PAID, BookingStatus.PARTIALLY_CANCELLED]),
        ),
        cancelled=Count("id", filter=Q(status=BookingStatus.CANCELLED)),
    )
    total_bookings = booking_counts["total"] or 0
    paid_bookings = booking_counts["paid"] or 0
    cancelled_bookings = booking_counts["cancelled"] or 0
    cancellation_rate_pct = (
        round((cancelled_bookings / total_bookings) * 100.0, 2) if total_bookings else 0.0
    )

    # 2. Payment revenue metrics (handles full, partial, and pending-refund payments accurately)
    captured_statuses = [
        PaymentStatus.SUCCEEDED,
        PaymentStatus.PARTIALLY_REFUNDED,
        PaymentStatus.REFUND_PENDING,
        PaymentStatus.REFUNDED,
    ]
    payments_qs = Payment.objects.filter(created_at__gte=since)
    effective_refund_expr = Case(
        When(refunded_amount__gt=Decimal("0.00"), then=F("refunded_amount")),
        When(status=PaymentStatus.REFUNDED, then=F("amount")),
        default=Decimal("0.00"),
        output_field=DecimalField(max_digits=12, decimal_places=2),
    )
    pay_agg = payments_qs.aggregate(
        gross=Sum("amount", filter=Q(status__in=captured_statuses)),
        refunded=Sum(effective_refund_expr),
    )
    gross_revenue = (pay_agg["gross"] or Decimal("0.00")).quantize(Decimal("0.01"))
    refunded_amount = (pay_agg["refunded"] or Decimal("0.00")).quantize(Decimal("0.01"))
    net_revenue = max(gross_revenue - refunded_amount, Decimal("0.00")).quantize(Decimal("0.01"))

    # 3. Luggage fees & ancillary option breakdown (paid/checked-in/boarded tickets only, never unpaid RESERVED)
    paid_tickets_qs = Ticket.objects.filter(
        booking__created_at__gte=since,
        status__in=PAID_TICKET_STATUSES,
    )
    ticket_agg = paid_tickets_qs.aggregate(
        luggage_fees=Sum("luggage_fee"),
        options_total=Sum("options_total"),
    )
    luggage_fee_total = (ticket_agg["luggage_fees"] or Decimal("0.00")).quantize(Decimal("0.01"))
    ancillary_options_total = (ticket_agg["options_total"] or Decimal("0.00")).quantize(
        Decimal("0.01")
    )

    cat_rows = (
        TicketOption.objects.filter(
            ticket__booking__created_at__gte=since,
            ticket__status__in=PAID_TICKET_STATUSES,
        )
        .values("option__category")
        .annotate(
            revenue=Sum(F("unit_price") * F("quantity")),
            count=Sum("quantity"),
        )
        .order_by("option__category")
    )
    option_categories = [
        {
            "category": row["option__category"],
            "count": row["count"] or 0,
            "revenue": str((row["revenue"] or Decimal("0.00")).quantize(Decimal("0.01"))),
        }
        for row in cat_rows
    ]

    # 4. Per-route load factor & revenue filtered by window_days (SQL group-by, zero N+1)
    flights_qs = Flight.objects.filter(departure_time__gte=since).exclude(
        status=FlightStatus.CANCELLED
    )
    route_flight_rows = (
        flights_qs.values("origin__code", "destination__code")
        .annotate(
            flights_count=Count("id"),
            total_capacity=Sum("airplane__total_capacity"),
        )
        .order_by("origin__code", "destination__code")
    )
    route_ticket_rows = (
        Ticket.objects.filter(
            flight__departure_time__gte=since,
            booking__created_at__gte=since,
            status__in=PAID_TICKET_STATUSES,
        )
        .values("flight__origin__code", "flight__destination__code")
        .annotate(
            seats_sold=Count("id"),
            revenue=Sum(F("base_fare") + F("options_total") + F("luggage_fee")),
        )
    )
    ticket_map = {
        (r["flight__origin__code"], r["flight__destination__code"]): r for r in route_ticket_rows
    }

    routes = []
    total_seats_sold = 0
    total_capacity_all = 0
    for r in route_flight_rows:
        orig = r["origin__code"]
        dest = r["destination__code"]
        cap = r["total_capacity"] or 0
        t_info = ticket_map.get((orig, dest))
        sold = int(t_info["seats_sold"] or 0) if t_info is not None else 0
        rev = ((t_info["revenue"] if t_info is not None else None) or Decimal("0.00")).quantize(
            Decimal("0.01")
        )
        lf = round((sold / cap) * 100.0, 2) if cap else 0.0
        total_seats_sold += sold
        total_capacity_all += cap
        routes.append(
            {
                "route": f"{orig} -> {dest}",
                "origin": orig,
                "destination": dest,
                "flights_count": r["flights_count"],
                "seats_sold": sold,
                "total_capacity": cap,
                "load_factor_pct": lf,
                "revenue": str(rev),
            }
        )
    routes.sort(key=lambda item: Decimal(item["revenue"]), reverse=True)
    avg_load_factor_pct = (
        round((total_seats_sold / total_capacity_all) * 100.0, 2) if total_capacity_all else 0.0
    )

    # 5. Fleet airworthiness & crew coverage
    fleet_counts = Airplane.objects.aggregate(
        active=Count("id", filter=Q(operational_status=AirplaneOperationalStatus.ACTIVE)),
        in_maintenance=Count(
            "id", filter=Q(operational_status=AirplaneOperationalStatus.IN_MAINTENANCE)
        ),
        grounded=Count("id", filter=Q(operational_status=AirplaneOperationalStatus.GROUNDED)),
    )
    scheduled_flights_count = Flight.objects.filter(status=FlightStatus.SCHEDULED).count()
    crewed_flight_ids = (
        FlightCrewAssignment.objects.filter(flight__status=FlightStatus.SCHEDULED)
        .values("flight_id")
        .annotate(
            captains=Count("id", filter=Q(assigned_role=CrewRole.CAPTAIN)),
            fos=Count("id", filter=Q(assigned_role=CrewRole.FIRST_OFFICER)),
        )
        .filter(captains__gte=1, fos__gte=1)
        .count()
    )
    crewed_flights_pct = (
        round((crewed_flight_ids / scheduled_flights_count) * 100.0, 2)
        if scheduled_flights_count
        else 0.0
    )

    return {
        "window_days": window_days,
        "kpis": {
            "gross_revenue": str(gross_revenue),
            "refunded_amount": str(refunded_amount),
            "net_revenue": str(net_revenue),
            "luggage_fee_total": str(luggage_fee_total),
            "ancillary_options_total": str(ancillary_options_total),
            "average_load_factor_pct": avg_load_factor_pct,
            "cancellation_rate_pct": cancellation_rate_pct,
            "total_bookings": total_bookings,
            "paid_bookings": paid_bookings,
            "cancelled_bookings": cancelled_bookings,
            "scheduled_flights": scheduled_flights_count,
            "active_airplanes": fleet_counts["active"] or 0,
            "in_maintenance_airplanes": fleet_counts["in_maintenance"] or 0,
            "grounded_airplanes": fleet_counts["grounded"] or 0,
            "crewed_flights_pct": crewed_flights_pct,
        },
        "routes": routes,
        "option_categories": option_categories,
    }
