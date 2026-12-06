import hashlib

from django.core.cache import cache
from django.db.models import Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import generics, status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.models import CustomerProfile
from apps.accounts.permissions import IsCheckInManagerOrAbove, IsGateManagerOrAbove
from apps.accounts.serializers import UserSerializer
from apps.flights.models import FlightStatus
from apps.integrations.idempotency import idempotent_endpoint
from apps.integrations.metrics import BOOKINGS_CREATED_TOTAL
from apps.integrations.pagination import OptionalPageNumberPagination

from .models import Booking, BookingStatus, Discount, DisruptionResolution, Ticket, TicketStatus
from .serializers import (
    BookingCreateSerializer,
    BookingSerializer,
    DiscountValidateSerializer,
    StaffCheckInSerializer,
    StaffGateBoardSerializer,
    TicketSerializer,
)
from .services import (
    claim_disrupted_ticket_refund,
    create_booking,
    online_check_in,
    staff_board_passenger,
    staff_check_in,
)
from .tokens import can_access_booking, make_booking_access_token

BOARDING_PASS_ALLOWED_STATUSES = frozenset(
    {TicketStatus.PAID, TicketStatus.CHECKED_IN, TicketStatus.BOARDED}
)
BOARDING_PASS_PDF_CACHE_TTL = 300


def _ticket_queryset():
    return Ticket.objects.select_related(
        "booking",
        "flight__origin",
        "flight__destination",
        "flight__airplane",
        "passenger",
        "seat_type",
    ).prefetch_related("ticket_options__option")


class BookingCreateView(APIView):
    permission_classes = [AllowAny]
    throttle_scope = "booking"

    @idempotent_endpoint
    def post(self, request):
        serializer = BookingCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        booking = create_booking(
            flight_id=data["flight_id"],
            seat_type_id=data["seat_type_id"],
            contact_email=data["contact_email"],
            passengers_data=data["passengers"],
            option_ids=data.get("option_ids", []),
            discount_code=data.get("discount_code") or None,
            authenticated_user=request.user if request.user.is_authenticated else None,
            return_flight_id=data.get("return_flight_id") or None,
            return_seat_type_id=data.get("return_seat_type_id") or None,
            hold_token=data.get("hold_token") or None,
            return_hold_token=data.get("return_hold_token") or None,
            redeem_miles=data.get("redeem_miles", 0),
        )
        BOOKINGS_CREATED_TOTAL.inc()
        booking = (
            Booking.objects.select_related("discount")
            .prefetch_related(
                "tickets__flight__origin",
                "tickets__flight__destination",
                "tickets__passenger",
                "tickets__seat_type",
                "tickets__ticket_options__option",
            )
            .get(pk=booking.pk)
        )
        payload = BookingSerializer(booking).data
        payload["access_token"] = make_booking_access_token(booking.booking_reference)
        return Response(payload, status=status.HTTP_201_CREATED)


class BookingDetailView(APIView):
    """Return booking details strictly to owner, Gate Manager+, or holder of signed guest access_token."""

    permission_classes = [AllowAny]
    throttle_scope = "booking_lookup"

    def get(self, request, booking_reference: str):
        booking = get_object_or_404(
            Booking.objects.select_related("discount").prefetch_related(
                "tickets__flight__origin",
                "tickets__flight__destination",
                "tickets__passenger",
                "tickets__seat_type",
                "tickets__ticket_options__option",
            ),
            booking_reference=booking_reference.strip().upper(),
        )
        if not can_access_booking(request, booking):
            err_status = (
                status.HTTP_403_FORBIDDEN
                if request.user and request.user.is_authenticated
                else status.HTTP_401_UNAUTHORIZED
            )
            return Response(
                {"detail": "Authentication or valid booking access_token is required."},
                status=err_status,
            )
        return Response(BookingSerializer(booking).data)


class ValidateDiscountView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        from apps.loyalty.services import user_meets_loyalty_tier

        serializer = DiscountValidateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        code = serializer.validated_data["code"].strip().upper()
        subtotal = serializer.validated_data["subtotal"]
        try:
            discount = Discount.objects.get(code=code)
        except Discount.DoesNotExist:
            return Response(
                {"valid": False, "detail": "Promo code not found."},
                status=status.HTTP_404_NOT_FOUND,
            )
        if not discount.is_valid_now():
            return Response(
                {"valid": False, "detail": "Promo code is expired or inactive."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if discount.min_loyalty_tier and not user_meets_loyalty_tier(
            request.user if request.user.is_authenticated else None,
            discount.min_loyalty_tier,
        ):
            return Response(
                {
                    "valid": False,
                    "detail": f"Promo code {discount.code} requires {discount.min_loyalty_tier} loyalty tier or higher.",
                },
                status=status.HTTP_403_FORBIDDEN,
            )
        discount_amount = discount.calculate_discount(subtotal)
        return Response(
            {
                "valid": True,
                "code": discount.code,
                "discount_type": discount.discount_type,
                "value": str(discount.value),
                "min_loyalty_tier": discount.min_loyalty_tier,
                "discount_amount": str(discount_amount),
                "final_total": str(max(subtotal - discount_amount, 0)),
            }
        )


class CabinetOverviewView(APIView):
    """Customer Personal Cabinet: profile, balance, upcoming flights, and previous flights."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        profile, _ = CustomerProfile.objects.get_or_create(user=request.user)
        now = timezone.now()
        try:
            limit = max(1, min(int(request.query_params.get("limit", "100")), 200))
        except (TypeError, ValueError):
            limit = 100
        tickets = _ticket_queryset().filter(booking__user=request.user)
        upcoming = tickets.filter(flight__departure_time__gte=now).order_by("flight__departure_time")[
            :limit
        ]
        previous = tickets.filter(flight__departure_time__lt=now).order_by("-flight__departure_time")[
            :limit
        ]
        return Response(
            {
                "user": UserSerializer(request.user).data,
                "balance": str(profile.balance),
                "upcoming_tickets": TicketSerializer(upcoming, many=True).data,
                "previous_tickets": TicketSerializer(previous, many=True).data,
            }
        )


class CabinetOnlineCheckInView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, ticket_code: str):
        ticket = online_check_in(ticket_code=ticket_code, user=request.user)
        ticket = _ticket_queryset().get(pk=ticket.pk)
        return Response(TicketSerializer(ticket).data, status=status.HTTP_200_OK)


class CabinetClaimDisruptionRefundView(APIView):
    """Self-service endpoint allowing a passenger to claim a 100% leg refund for a DISRUPTED ticket."""

    permission_classes = [IsAuthenticated]

    @idempotent_endpoint
    def post(self, request, ticket_code: str):
        ticket, refund_amount, refund_destination = claim_disrupted_ticket_refund(
            ticket_code=ticket_code, actor=request.user
        )
        ticket = _ticket_queryset().get(pk=ticket.pk)
        return Response(
            {
                "ticket": TicketSerializer(ticket).data,
                "refund_amount": str(refund_amount),
                "refund_destination": refund_destination,
            },
            status=status.HTTP_200_OK,
        )


class CabinetBoardingPassPdfView(APIView):
    """Download a printable PDF boarding pass with embedded QR code for a paid, active owned ticket."""

    permission_classes = [IsAuthenticated]

    def get(self, request, ticket_code: str):
        from decimal import Decimal

        from .pdf import generate_boarding_pass_pdf

        ticket = get_object_or_404(
            _ticket_queryset(),
            ticket_code=ticket_code.strip().upper(),
            booking__user=request.user,
        )
        from apps.fleet.models import AirplaneOperationalStatus

        # M-5 + SEC-7: Refuse boarding pass generation for unpaid, disrupted, cancelled, refunded, or grounded flights
        if (
            ticket.booking.status not in (BookingStatus.PAID, BookingStatus.PARTIALLY_CANCELLED)
            or ticket.status not in BOARDING_PASS_ALLOWED_STATUSES
            or ticket.disruption_resolution != DisruptionResolution.NONE
            or ticket.refunded_amount > Decimal("0.00")
            or ticket.flight.status == FlightStatus.CANCELLED
            or ticket.flight.airplane.operational_status == AirplaneOperationalStatus.GROUNDED
        ):
            return Response(
                {
                    "detail": (
                        "Boarding pass PDF is only available for paid, active tickets on airworthy, non-cancelled flights."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        fingerprint = (
            f"{ticket.ticket_code}:{ticket.status}:{ticket.seat_number}:"
            f"{ticket.flight.gate}:{ticket.flight.departure_time.isoformat()}"
        )
        etag = hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()[:24]
        if request.headers.get("If-None-Match") == f'"{etag}"':
            return HttpResponse(status=status.HTTP_304_NOT_MODIFIED)

        cache_key = f"djangoair:pdf:bp:{etag}"
        pdf_bytes = cache.get(cache_key)
        if not isinstance(pdf_bytes, (bytes, bytearray)):
            pdf_bytes = generate_boarding_pass_pdf(ticket)
            cache.set(cache_key, pdf_bytes, timeout=BOARDING_PASS_PDF_CACHE_TTL)

        response = HttpResponse(bytes(pdf_bytes), content_type="application/pdf")
        response["Content-Disposition"] = (
            f'attachment; filename="boarding-pass-{ticket.ticket_code}.pdf"'
        )
        response["ETag"] = f'"{etag}"'
        response["Cache-Control"] = f"private, max-age={BOARDING_PASS_PDF_CACHE_TTL}"
        return response


class StaffTicketListView(generics.ListAPIView):
    permission_classes = [IsGateManagerOrAbove]
    serializer_class = TicketSerializer
    pagination_class = OptionalPageNumberPagination

    def get_queryset(self):
        qs = _ticket_queryset().order_by("-booking__created_at")
        q = self.request.query_params.get("q", "").strip()
        if q:
            qs = qs.filter(
                Q(ticket_code__icontains=q)
                | Q(booking__booking_reference__icontains=q)
                | Q(flight__flight_number__icontains=q)
                | Q(passenger__last_name__icontains=q)
            )
        return qs

    def list(self, request, *args, **kwargs):
        queryset = self.filter_queryset(self.get_queryset())
        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        serializer = self.get_serializer(queryset[:100], many=True)
        return Response(serializer.data)


class StaffTicketDetailView(APIView):
    permission_classes = [IsGateManagerOrAbove]

    def get(self, request, ticket_code: str):
        ticket = get_object_or_404(_ticket_queryset(), ticket_code=ticket_code.strip().upper())
        return Response(TicketSerializer(ticket).data)


class StaffCheckInView(APIView):
    """Check-in Manager (and Supervisor) action: check in passenger, add options, take luggage fee."""

    permission_classes = [IsCheckInManagerOrAbove]

    def post(self, request):
        serializer = StaffCheckInSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        ticket = staff_check_in(
            ticket_code=data["ticket_code"],
            staff_user=request.user,
            option_ids=data.get("option_ids", []),
            luggage_fee=data.get("luggage_fee", 0),
        )
        ticket = _ticket_queryset().get(pk=ticket.pk)
        return Response(TicketSerializer(ticket).data, status=status.HTTP_200_OK)


class StaffGateBoardView(APIView):
    """Gate Manager (and above) action: board a checked-in passenger using ticket_code."""

    permission_classes = [IsGateManagerOrAbove]

    def post(self, request):
        serializer = StaffGateBoardSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        ticket = staff_board_passenger(
            ticket_code=serializer.validated_data["ticket_code"],
            staff_user=request.user,
        )
        ticket = _ticket_queryset().get(pk=ticket.pk)
        return Response(TicketSerializer(ticket).data, status=status.HTTP_200_OK)
