import ipaddress

from rest_framework import generics, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.models import UserRole
from apps.integrations.pagination import OptionalPageNumberPagination

from .models import DataSubjectRequest
from .serializers import (
    ConsentRecordSerializer,
    ConsentUpdateInputSerializer,
    DataSubjectRequestSerializer,
    ErasureRequestInputSerializer,
)
from .services import (
    CURRENT_PRIVACY_POLICY_VERSION,
    PrivacyActionError,
    erase_user_personal_data,
    export_user_personal_data,
    get_latest_consents,
    record_consent,
)


def _parse_valid_ip(candidate: str | None) -> str | None:
    if not candidate:
        return None
    raw = candidate.strip()
    if not raw:
        return None
    try:
        return str(ipaddress.ip_address(raw))
    except ValueError:
        return None


def _extract_client_ip(request) -> str | None:
    """Safely extract and validate client IP without trusting spoofed leftmost X-Forwarded-For."""
    # Prefer X-Real-IP set directly by trusted reverse proxy (Nginx sets $remote_addr)
    real_ip = _parse_valid_ip(request.META.get("HTTP_X_REAL_IP"))
    if real_ip:
        return real_ip

    # Otherwise prefer rightmost valid X-Forwarded-For hop (added by reverse proxy), then REMOTE_ADDR
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if forwarded:
        for part in reversed(forwarded.split(",")):
            parsed = _parse_valid_ip(part)
            if parsed:
                return parsed

    return _parse_valid_ip(request.META.get("REMOTE_ADDR"))


class PrivacyConsentsView(APIView):
    """View latest GDPR consents & append immutable consent grant/withdrawal records."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response(
            {
                "policy_version": CURRENT_PRIVACY_POLICY_VERSION,
                "consents": list(get_latest_consents(request.user).values()),
            },
            status=status.HTTP_200_OK,
        )

    def post(self, request):
        serializer = ConsentUpdateInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        record = record_consent(
            user=request.user,
            consent_type=data["consent_type"],
            granted=data["granted"],
            policy_version=data.get("policy_version", CURRENT_PRIVACY_POLICY_VERSION),
            ip_address=_extract_client_ip(request),
            user_agent=request.META.get("HTTP_USER_AGENT", ""),
        )
        return Response(ConsentRecordSerializer(record).data, status=status.HTTP_201_CREATED)


class PrivacyDataExportView(APIView):
    """GDPR Article 15/20 Right of Access & Data Portability JSON export."""

    permission_classes = [IsAuthenticated]
    throttle_scope = "privacy"

    def get(self, request):
        bundle, dsar = export_user_personal_data(request.user)
        response = Response(
            {
                "dsar_id": str(dsar.id),
                "export": bundle,
            },
            status=status.HTTP_200_OK,
        )
        response["Content-Disposition"] = 'attachment; filename="djangoair-dsar-export.json"'
        return response


class PrivacyErasureView(APIView):
    """GDPR Article 17 Right to Erasure via irreversible, accounting-safe PII anonymization."""

    permission_classes = [IsAuthenticated]
    throttle_scope = "privacy"

    def post(self, request):
        serializer = ErasureRequestInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            dsar = erase_user_personal_data(
                user=request.user,
                confirm_email=serializer.validated_data["confirm_email"],
            )
        except PrivacyActionError as exc:
            return Response({"detail": exc.detail}, status=exc.status_code)

        return Response(DataSubjectRequestSerializer(dsar).data, status=status.HTTP_200_OK)


class DataSubjectRequestListView(generics.ListAPIView):
    """List GDPR Data Subject Requests for the current user (or all for Supervisors)."""

    permission_classes = [IsAuthenticated]
    serializer_class = DataSubjectRequestSerializer
    pagination_class = OptionalPageNumberPagination

    def get_queryset(self):
        qs = DataSubjectRequest.objects.all()
        user = self.request.user
        if not user.is_authenticated:
            return qs.none()
        if user.is_superuser or user.role == UserRole.SUPERVISOR:
            return qs
        return qs.filter(user=user)
