import uuid
from datetime import UTC, datetime, timedelta

from django.db.models import Count, F, IntegerField, OuterRef, Subquery
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404
from django.utils.dateparse import parse_date
from rest_framework import generics, serializers, status
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.permissions import IsCheckInManagerOrAbove, IsSupervisor
from apps.integrations.events import publish_domain_event
from apps.integrations.pagination import OptionalPageNumberPagination
from apps.privacy.views import _extract_client_ip

from .models import Flight, FlightStatus, Option
from .seat_map import (
    DEFAULT_SEAT_HOLD_TTL_SECONDS,
    MAX_SEATS_PER_HOLD,
    SeatHoldConflictError,
    SeatHoldValidationError,
    get_flight_seat_map,
    hold_seats,
    release_seats,
)
from .serializers import FlightCreateSerializer, FlightListSerializer, OptionSerializer
from .services import FlightAlreadyCancelledError, cancel_flight_and_refund


class SeatHoldInputSerializer(serializers.Serializer):
    seat_numbers = serializers.ListField(
        child=serializers.CharField(max_length=12),
        min_length=1,
        max_length=MAX_SEATS_PER_HOLD,
    )
    hold_token = serializers.CharField(max_length=64, required=False, allow_blank=True, allow_null=True)
    ttl_seconds = serializers.IntegerField(
        required=False, default=DEFAULT_SEAT_HOLD_TTL_SECONDS, min_value=30, max_value=1800
    )


def _filter_scheduled_flights(
    *, destination: str = "", origin: str = "", date_str: str = "", min_available_seats: int = 0
):
    from apps.bookings.models import Ticket, TicketStatus

    qs = (
        Flight.objects.select_related("origin", "destination", "airplane")
        .prefetch_related("airplane__seat_configs__seat_type", "available_options")
        .filter(status=FlightStatus.SCHEDULED)
    )
    if destination:
        if len(destination) <= 8:
            qs = qs.filter(destination__code=destination.upper())
        else:
            try:
                dest_uuid = uuid.UUID(destination)
            except ValueError as exc:
                raise ValidationError(
                    {"destination": "Destination must be an airport code or valid UUID."}
                ) from exc
            qs = qs.filter(destination__id=dest_uuid)
    if origin:
        if len(origin) <= 8:
            qs = qs.filter(origin__code=origin.upper())
        else:
            try:
                origin_uuid = uuid.UUID(origin)
            except ValueError as exc:
                raise ValidationError(
                    {"origin": "Origin must be an airport code or valid UUID."}
                ) from exc
            qs = qs.filter(origin__id=origin_uuid)
    if date_str:
        parsed = parse_date(date_str)
        if parsed:
            # Index-friendly half-open UTC range instead of DATE(departure_time) cast
            day_start = datetime(parsed.year, parsed.month, parsed.day, tzinfo=UTC)
            day_end = day_start + timedelta(days=1)
            qs = qs.filter(departure_time__gte=day_start, departure_time__lt=day_end)
    if min_available_seats > 0:
        booked_subquery = (
            Ticket.objects.filter(flight_id=OuterRef("pk"))
            .exclude(status=TicketStatus.CANCELLED)
            .values("flight_id")
            .annotate(cnt=Count("id"))
            .values("cnt")[:1]
        )
        qs = qs.annotate(
            _booked_total=Coalesce(Subquery(booked_subquery, output_field=IntegerField()), 0),
            _avail_total=F("airplane__total_capacity") - F("_booked_total"),
        ).filter(_avail_total__gte=min_available_seats)
    return qs


class FlightSearchView(generics.ListAPIView):
    """Customer flight search (one-way or round-trip when return_date is provided)."""

    serializer_class = FlightListSerializer
    permission_classes = [AllowAny]
    pagination_class = OptionalPageNumberPagination

    def get_queryset(self):
        return _filter_scheduled_flights(
            destination=self.request.query_params.get("destination", "").strip(),
            origin=self.request.query_params.get("origin", "").strip(),
            date_str=self.request.query_params.get("date", "").strip(),
        )

    def list(self, request, *args, **kwargs):
        raw_passengers = request.query_params.get("passengers", "1")
        try:
            passengers = int(raw_passengers or 1)
        except (TypeError, ValueError) as exc:
            raise ValidationError({"passengers": "Passengers must be a positive integer."}) from exc
        if passengers < 1:
            raise ValidationError({"passengers": "Passengers must be at least 1."})
        return_date = request.query_params.get("return_date", "").strip()
        origin = request.query_params.get("origin", "").strip()
        destination = request.query_params.get("destination", "").strip()
        date_str = request.query_params.get("date", "").strip()

        base_qs = _filter_scheduled_flights(
            destination=destination,
            origin=origin,
            date_str=date_str,
            min_available_seats=passengers,
        )

        if return_date:
            outbound_flights = Flight.attach_booked_counts(list(base_qs))
            default_opts = list(Option.objects.filter(is_active=True))
            return_origin = destination
            return_dest = origin
            ret_qs = _filter_scheduled_flights(
                origin=return_origin,
                destination=return_dest,
                date_str=return_date,
                min_available_seats=passengers,
            )
            if not return_dest and outbound_flights:
                outbound_origins = {f.origin.code for f in outbound_flights}
                ret_qs = ret_qs.filter(destination__code__in=outbound_origins)
            ret_flights = Flight.attach_booked_counts(list(ret_qs))

            ctx = {"default_active_options": default_opts}
            return Response(
                {
                    "trip_type": "round_trip",
                    "outbound": self.get_serializer(outbound_flights, many=True, context=ctx).data,
                    "return": self.get_serializer(ret_flights, many=True, context=ctx).data,
                }
            )

        # Paginate in SQL BEFORE materializing flights or attaching booked counts
        page = self.paginate_queryset(base_qs)
        if page is not None:
            flights_page = Flight.attach_booked_counts(list(page))
            default_opts = list(Option.objects.filter(is_active=True))
            serializer = self.get_serializer(
                flights_page, many=True, context={"default_active_options": default_opts}
            )
            return self.get_paginated_response(serializer.data)

        flights_all = Flight.attach_booked_counts(list(base_qs))
        default_opts = list(Option.objects.filter(is_active=True))
        serializer = self.get_serializer(
            flights_all, many=True, context={"default_active_options": default_opts}
        )
        return Response(serializer.data)


class FlightDetailView(generics.RetrieveAPIView):
    queryset = Flight.objects.select_related("origin", "destination", "airplane").prefetch_related(
        "airplane__seat_configs__seat_type", "available_options"
    )
    serializer_class = FlightListSerializer
    permission_classes = [AllowAny]


class FlightSeatMapView(APIView):
    """Return interactive aircraft cabin seat grid with live occupied and Redis-held statuses."""

    permission_classes = [AllowAny]

    def get(self, request, pk):
        flight = get_object_or_404(
            Flight.objects.select_related("airplane").prefetch_related(
                "airplane__seat_configs__seat_type"
            ),
            pk=pk,
        )
        hold_token = request.query_params.get("hold_token", "").strip() or None
        return Response(get_flight_seat_map(flight, hold_token=hold_token))


class FlightSeatHoldView(APIView):
    """Place (POST) or release (DELETE) bounded temporary Redis TTL seat holds during checkout."""

    permission_classes = [AllowAny]
    throttle_scope = "seat_hold"

    def post(self, request, pk):
        flight = get_object_or_404(
            Flight.objects.select_related("airplane").prefetch_related(
                "airplane__seat_configs__seat_type"
            ),
            pk=pk,
        )
        serializer = SeatHoldInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        client_key = (
            f"user:{request.user.id}"
            if request.user and request.user.is_authenticated
            else f"ip:{_extract_client_ip(request) or 'unknown'}"
        )
        try:
            result = hold_seats(
                flight=flight,
                seat_numbers=data["seat_numbers"],
                hold_token=data.get("hold_token") or None,
                ttl_seconds=data["ttl_seconds"],
                client_key=client_key,
            )
        except SeatHoldValidationError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except SeatHoldConflictError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_409_CONFLICT)
        return Response(result, status=status.HTTP_200_OK)

    def delete(self, request, pk):
        seat_numbers = request.data.get("seat_numbers") or []
        hold_token = str(request.data.get("hold_token") or "").strip()
        if not hold_token or not isinstance(seat_numbers, list):
            return Response(
                {"detail": "hold_token and seat_numbers list are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        result = release_seats(
            flight_id=str(pk),
            seat_numbers=seat_numbers,
            hold_token=hold_token,
        )
        return Response(result, status=status.HTTP_200_OK)


class StaffFlightListCreateView(generics.ListCreateAPIView):
    queryset = Flight.objects.select_related("origin", "destination", "airplane").prefetch_related(
        "airplane__seat_configs__seat_type", "available_options"
    )
    pagination_class = OptionalPageNumberPagination

    def get_permissions(self):
        if self.request.method == "POST":
            return [IsSupervisor()]
        return [IsCheckInManagerOrAbove()]

    def get_serializer_class(self):
        if self.request.method == "POST":
            return FlightCreateSerializer
        return FlightListSerializer

    def list(self, request, *args, **kwargs):
        qs = self.get_queryset()
        page = self.paginate_queryset(qs)
        if page is not None:
            flights = Flight.attach_booked_counts(list(page))
            default_opts = list(Option.objects.filter(is_active=True))
            serializer = self.get_serializer(
                flights, many=True, context={"default_active_options": default_opts}
            )
            return self.get_paginated_response(serializer.data)

        flights = Flight.attach_booked_counts(list(qs))
        default_opts = list(Option.objects.filter(is_active=True))
        serializer = self.get_serializer(
            flights, many=True, context={"default_active_options": default_opts}
        )
        return Response(serializer.data)

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        flight = serializer.save()
        if not flight.available_options.exists():
            flight.available_options.set(Option.objects.filter(is_active=True))
        publish_domain_event(
            "flight.created",
            {
                "flight_id": str(flight.id),
                "flight_number": flight.flight_number,
                "origin": flight.origin.code,
                "destination": flight.destination.code,
                "departure_time": flight.departure_time.isoformat(),
                "gate": flight.gate,
            },
        )
        return Response(FlightListSerializer(flight).data, status=status.HTTP_201_CREATED)


class StaffFlightCancelView(APIView):
    """Supervisor action to cancel a flight in REFUND (default) or PASSENGER_CHOICE mode."""

    permission_classes = [IsSupervisor]

    def post(self, request, pk):
        resolution_mode = str(request.data.get("resolution_mode") or "REFUND").strip().upper()
        try:
            result = cancel_flight_and_refund(pk, resolution_mode=resolution_mode)
        except FlightAlreadyCancelledError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        return Response(
            {
                "flight": FlightListSerializer(result.flight).data,
                "refunded_bookings": result.refunded_bookings,
                "disrupted_tickets": result.disrupted_tickets,
                "resolution_mode": result.resolution_mode,
            },
            status=status.HTTP_200_OK,
        )


class StaffOptionListCreateView(generics.ListCreateAPIView):
    queryset = Option.objects.all()
    serializer_class = OptionSerializer
    pagination_class = OptionalPageNumberPagination

    def get_permissions(self):
        if self.request.method == "POST":
            return [IsSupervisor()]
        return [IsCheckInManagerOrAbove()]


class StaffOptionDetailView(generics.RetrieveUpdateDestroyAPIView):
    queryset = Option.objects.all()
    serializer_class = OptionSerializer
    permission_classes = [IsSupervisor]


class StaffSupervisorAnalyticsView(APIView):
    """Supervisor revenue, cabin load factor, luggage/ancillary fees, cancellation rate & fleet KPIs."""

    permission_classes = [IsSupervisor]

    def get(self, request):
        from .analytics import compute_supervisor_analytics

        raw_days = request.query_params.get("days", "30")
        try:
            days = int(raw_days)
        except (TypeError, ValueError):
            days = 30
        return Response(compute_supervisor_analytics(days=days))
