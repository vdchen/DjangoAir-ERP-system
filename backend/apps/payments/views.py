import hashlib

from django.conf import settings
from django.core.cache import cache
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.bookings.models import Booking
from apps.bookings.pdf import generate_invoice_pdf
from apps.bookings.serializers import BookingSerializer
from apps.bookings.tokens import can_access_booking, make_booking_access_token
from apps.integrations.idempotency import idempotent_endpoint

from .models import Payment, PaymentPurpose
from .serializers import (
    BalanceTopUpSerializer,
    PaymentChargeInputSerializer,
    PaymentIntentCreateSerializer,
    PaymentSerializer,
)
from .services import (
    PaymentProcessingError,
    charge_booking_payment,
    create_stripe_payment_intent,
    handle_stripe_webhook_event,
    top_up_customer_balance,
)

INVOICE_PDF_CACHE_TTL = 300


def _authorize_booking_payment_request(request, booking_reference: str | None) -> Response | None:
    """Verify owner, Gate Manager+, or signed guest access_token before creating intents or charging."""
    ref = (booking_reference or "").strip().upper()
    if not ref:
        return None
    booking = Booking.objects.filter(booking_reference=ref).first()
    if booking is None:
        return None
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
    return None


class PaymentConfigView(APIView):
    """Public metadata telling the SPA whether Stripe Elements or emulated checkout is active."""

    permission_classes = [AllowAny]

    def get(self, _request):
        return Response(
            {
                "provider": getattr(settings, "PAYMENT_PROVIDER", "emulated"),
                "stripe_publishable_key": getattr(settings, "STRIPE_PUBLISHABLE_KEY", ""),
            }
        )


class PaymentCreateIntentView(APIView):
    """Initialize a Stripe PaymentIntent for PCI-DSS SAQ-A Stripe Elements confirmation."""

    permission_classes = [AllowAny]
    throttle_scope = "booking"

    @idempotent_endpoint
    def post(self, request):
        serializer = PaymentIntentCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        if data["purpose"] == PaymentPurpose.BOOKING:
            denied = _authorize_booking_payment_request(request, data.get("booking_reference"))
            if denied is not None:
                return denied
        try:
            payload = create_stripe_payment_intent(
                booking_reference=data.get("booking_reference") or None,
                purpose=data["purpose"],
                amount=data.get("amount"),
                authenticated_user=request.user if request.user.is_authenticated else None,
                idempotency_key=request.headers.get("Idempotency-Key"),
            )
        except PaymentProcessingError as exc:
            return Response({"detail": exc.detail}, status=exc.status_code)
        return Response(payload, status=status.HTTP_201_CREATED)


class PaymentChargeView(APIView):
    """Process card (emulated or Stripe Elements pm_/pi_) or cabinet-balance payment for a booking."""

    permission_classes = [AllowAny]
    throttle_scope = "booking"

    @idempotent_endpoint
    def post(self, request):
        serializer = PaymentChargeInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        if data["payment_method"] != "BALANCE":
            denied = _authorize_booking_payment_request(request, data["booking_reference"])
            if denied is not None:
                return denied

        try:
            result = charge_booking_payment(
                booking_reference=data["booking_reference"],
                payment_method=data["payment_method"],
                card_number=data["card_number"],
                exp_month=data["exp_month"],
                exp_year=data["exp_year"],
                cvv=data["cvv"],
                cardholder_name=data["cardholder_name"],
                payment_method_id=data["payment_method_id"],
                payment_intent_id=data["payment_intent_id"],
                idempotency_key=request.headers.get("Idempotency-Key"),
                authenticated_user=request.user if request.user.is_authenticated else None,
            )
        except PaymentProcessingError as exc:
            body: dict = {"detail": exc.detail}
            if exc.payment is not None:
                body["payment"] = PaymentSerializer(exc.payment).data
            if exc.requires_action:
                body["requires_action"] = True
                body["client_secret"] = exc.client_secret
            return Response(body, status=exc.status_code)

        if not result.success:
            err_body: dict = {
                "detail": result.error_detail,
                "payment": PaymentSerializer(result.payment).data,
            }
            if result.requires_action:
                err_body["requires_action"] = True
                err_body["client_secret"] = result.client_secret
            return Response(err_body, status=result.status_code)

        return Response(
            {
                "booking": BookingSerializer(result.booking).data,
                "payment": PaymentSerializer(result.payment).data,
                "access_token": make_booking_access_token(result.booking.booking_reference),
                "cabinet_credentials_emailed": True,
                "password_setup_emailed": result.password_setup_emailed,
                "new_cabinet_account": result.password_setup_emailed,
            },
            status=status.HTTP_200_OK,
        )


def _authorize_payment_invoice(request, payment: Payment) -> Response | None:
    if payment.booking is None:
        return Response(
            {"detail": "Invoice is only available for booking payments."},
            status=status.HTTP_404_NOT_FOUND,
        )
    if not can_access_booking(request, payment.booking):
        err_status = (
            status.HTTP_403_FORBIDDEN
            if request.user and request.user.is_authenticated
            else status.HTTP_401_UNAUTHORIZED
        )
        return Response(
            {"detail": "Authentication or valid booking access_token is required."},
            status=err_status,
        )
    return None


class InvoiceDetailView(APIView):
    """Return itemized invoice JSON strictly to owner, Gate Manager+, or valid guest access_token."""

    permission_classes = [AllowAny]
    throttle_scope = "booking_lookup"

    def get(self, request, pk):
        payment = get_object_or_404(
            Payment.objects.select_related("booking__discount").prefetch_related(
                "booking__tickets__passenger",
                "booking__tickets__flight__origin",
                "booking__tickets__flight__destination",
                "booking__tickets__seat_type",
                "booking__tickets__ticket_options__option",
            ),
            pk=pk,
        )
        denied = _authorize_payment_invoice(request, payment)
        if denied is not None:
            return denied

        booking = payment.booking
        assert booking is not None
        items = [
            {
                "ticket_code": t.ticket_code,
                "passenger": t.passenger.full_name,
                "flight": f"{t.flight.flight_number} ({t.flight.origin.code} -> {t.flight.destination.code})",
                "seat": f"{t.seat_number} ({t.seat_type.name})",
                "base_fare": str(t.base_fare),
                "options_total": str(t.options_total),
                "luggage_fee": str(t.luggage_fee),
            }
            for t in booking.tickets.all()
        ]
        return Response(
            {
                "invoice_number": payment.invoice_number,
                "transaction_id": payment.transaction_id,
                "booking_reference": booking.booking_reference,
                "contact_email": booking.contact_email,
                "status": payment.status,
                "paid_at": payment.paid_at,
                "subtotal": str(booking.subtotal_amount),
                "discount": str(booking.discount_amount),
                "miles_redeemed": booking.miles_redeemed,
                "miles_discount": str(booking.miles_discount_amount),
                "total": str(payment.amount),
                "currency": payment.currency,
                "items": items,
            }
        )


class CabinetBalanceTopUpView(APIView):
    """Idempotently top up Personal Cabinet balance with immutable Payment ledger recording."""

    permission_classes = [IsAuthenticated]
    throttle_scope = "booking"

    @idempotent_endpoint
    def post(self, request):
        serializer = BalanceTopUpSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            res = top_up_customer_balance(
                user=request.user,
                amount=data["amount"],
                card_number=data["card_number"],
                exp_month=data["exp_month"],
                exp_year=data["exp_year"],
                cvv=data["cvv"],
                payment_method_id=data["payment_method_id"],
                payment_intent_id=data["payment_intent_id"],
                idempotency_key=request.headers.get("Idempotency-Key"),
            )
        except PaymentProcessingError as exc:
            body: dict = {"detail": exc.detail}
            if exc.requires_action:
                body["requires_action"] = True
                body["client_secret"] = exc.client_secret
            return Response(body, status=exc.status_code)

        return Response(
            {
                "payment_id": str(res.payment.id),
                "transaction_id": res.transaction_id,
                "credited_amount": str(res.credited_amount),
                "balance": str(res.balance),
            },
            status=status.HTTP_200_OK,
        )


class InvoicePdfView(APIView):
    """Download an itemized cached PDF receipt/invoice strictly for authorized owner/staff/token holder."""

    permission_classes = [AllowAny]
    throttle_scope = "booking_lookup"

    def get(self, request, pk):
        payment = get_object_or_404(Payment.objects.select_related("booking"), pk=pk)
        denied = _authorize_payment_invoice(request, payment)
        if denied is not None:
            return denied

        fingerprint = f"{payment.id}:{payment.invoice_number}:{payment.status}:{payment.amount}"
        etag = hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()[:24]
        if request.headers.get("If-None-Match") == f'"{etag}"':
            return HttpResponse(status=status.HTTP_304_NOT_MODIFIED)

        cache_key = f"djangoair:pdf:inv:{etag}"
        pdf_bytes = cache.get(cache_key)
        if not isinstance(pdf_bytes, (bytes, bytearray)):
            pdf_bytes = generate_invoice_pdf(payment)
            cache.set(cache_key, pdf_bytes, timeout=INVOICE_PDF_CACHE_TTL)

        response = HttpResponse(bytes(pdf_bytes), content_type="application/pdf")
        response["Content-Disposition"] = (
            f'attachment; filename="invoice-{payment.invoice_number}.pdf"'
        )
        response["ETag"] = f'"{etag}"'
        response["Cache-Control"] = f"private, max-age={INVOICE_PDF_CACHE_TTL}"
        return response


class StripeWebhookView(APIView):
    """Receive and verify signed Stripe PaymentIntent webhook events."""

    permission_classes = [AllowAny]
    authentication_classes: list = []
    throttle_classes: list = []

    def post(self, request):
        import stripe

        webhook_secret = getattr(settings, "STRIPE_WEBHOOK_SECRET", "").strip()
        if not webhook_secret:
            return Response(
                {"detail": "Stripe webhook receiver is not configured."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        sig_header = request.headers.get("Stripe-Signature", "")
        if not sig_header:
            return Response(
                {"detail": "Missing Stripe-Signature header."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            event = stripe.Webhook.construct_event(request.body, sig_header, webhook_secret)
        except ValueError:
            return Response(
                {"detail": "Invalid Stripe webhook payload."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except stripe.SignatureVerificationError:
            return Response(
                {"detail": "Invalid Stripe webhook signature."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        result = handle_stripe_webhook_event(event)
        return Response(result, status=status.HTTP_200_OK)
