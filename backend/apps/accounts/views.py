from django.conf import settings
from django.db import transaction
from rest_framework import generics, status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.views import TokenRefreshView

from apps.integrations.pagination import OptionalPageNumberPagination
from apps.notifications.tasks import send_password_reset_email

from .models import User, UserRole
from .oauth import (
    authenticate_or_link_google_user,
    link_google_account_for_user,
    verify_dev_mock_google_identity,
    verify_google_id_token,
)
from .permissions import IsSupervisor
from .serializers import (
    CustomerRegisterSerializer,
    GoogleOAuthLoginSerializer,
    LoginSerializer,
    LogoutSerializer,
    PasswordChangeSerializer,
    PasswordResetConfirmSerializer,
    PasswordResetRequestSerializer,
    RoleSyncedTokenRefreshSerializer,
    StaffCreateSerializer,
    UserSerializer,
)
from .tokens import (
    blacklist_all_user_tokens,
    build_password_setup_token,
    issue_tokens_for_user,
    verify_password_setup_token,
)


class LoginView(APIView):
    permission_classes = [AllowAny]
    throttle_scope = "auth"

    def post(self, request):
        serializer = LoginSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return Response(serializer.validated_data, status=status.HTTP_200_OK)


class ThrottledTokenRefreshView(TokenRefreshView):
    """Rate-limited JWT refresh endpoint with rotating + blacklisted refresh tokens & DB role sync."""

    permission_classes = (AllowAny,)  # type: ignore[assignment]
    serializer_class = RoleSyncedTokenRefreshSerializer
    throttle_scope = "auth"


class LogoutView(APIView):
    """Blacklist the submitted refresh token so sessions can be explicitly revoked."""

    permission_classes = [IsAuthenticated]
    throttle_scope = "auth"

    def post(self, request):
        serializer = LogoutSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        raw_refresh = serializer.validated_data["refresh"]
        try:
            token = RefreshToken(raw_refresh)
            if str(token.get("user_id", "")) != str(request.user.id):
                return Response(
                    {"detail": "Refresh token does not belong to the authenticated user."},
                    status=status.HTTP_403_FORBIDDEN,
                )
            token.blacklist()
        except TokenError:
            return Response(
                {"detail": "Invalid or already revoked refresh token."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(status=status.HTTP_205_RESET_CONTENT)


class PasswordChangeView(APIView):
    """Change password for an authenticated user and revoke all outstanding refresh tokens."""

    permission_classes = [IsAuthenticated]
    throttle_scope = "auth"

    def post(self, request):
        serializer = PasswordChangeSerializer(
            data=request.data, context={"user": request.user}
        )
        serializer.is_valid(raise_exception=True)
        if not request.user.check_password(serializer.validated_data["old_password"]):
            return Response(
                {"old_password": ["Current password is incorrect."]},
                status=status.HTTP_400_BAD_REQUEST,
            )
        request.user.set_password(serializer.validated_data["new_password"])
        request.user.save(update_fields=["password"])
        blacklist_all_user_tokens(request.user)
        return Response({"detail": "Password updated successfully."}, status=status.HTTP_200_OK)


class PasswordResetRequestView(APIView):
    """Send a signed one-time password reset token by email without leaking account existence."""

    permission_classes = [AllowAny]
    throttle_scope = "auth"

    def post(self, request):
        serializer = PasswordResetRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        email = serializer.validated_data["email"].strip().lower()
        user = User.objects.filter(email__iexact=email, is_active=True).first()
        if user:
            uid, token = build_password_setup_token(user)
            user_id = str(user.id)
            transaction.on_commit(
                lambda: send_password_reset_email.delay(user_id, uid, token)
            )
        return Response(
            {
                "detail": "If an active account exists for that email, password reset instructions have been sent."
            },
            status=status.HTTP_200_OK,
        )


class PasswordResetConfirmView(APIView):
    """Verify signed one-time reset/setup token, apply new strong password, and revoke old tokens."""

    permission_classes = [AllowAny]
    throttle_scope = "auth"

    def post(self, request):
        serializer = PasswordResetConfirmSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = verify_password_setup_token(
            serializer.validated_data["uid"],
            serializer.validated_data["token"],
        )
        if not user:
            return Response(
                {"detail": "Invalid or expired password reset token."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        user.set_password(serializer.validated_data["new_password"])
        user.save(update_fields=["password"])
        blacklist_all_user_tokens(user)
        return Response({"detail": "Password has been set successfully."}, status=status.HTTP_200_OK)


class RegisterView(APIView):
    permission_classes = [AllowAny]
    throttle_scope = "auth"

    def post(self, request):
        serializer = CustomerRegisterSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = serializer.save()
        refresh = issue_tokens_for_user(user)
        return Response(
            {
                "access": str(refresh.access_token),
                "refresh": str(refresh),
                "user": UserSerializer(user).data,
            },
            status=status.HTTP_201_CREATED,
        )


class GoogleOAuthConfigView(APIView):
    """Public metadata informing the Customer SPA whether Google OAuth2 / dev mock is enabled."""

    permission_classes = [AllowAny]

    def get(self, _request):
        return Response(
            {
                "enabled": bool(
                    settings.GOOGLE_OAUTH_CLIENT_ID or settings.GOOGLE_OAUTH_DEV_MOCK_ENABLED
                ),
                "client_id": settings.GOOGLE_OAUTH_CLIENT_ID,
                "dev_mock_enabled": settings.GOOGLE_OAUTH_DEV_MOCK_ENABLED,
            }
        )


def _extract_google_identity(data: dict):
    if data.get("dev_mock"):
        return verify_dev_mock_google_identity(
            email=data.get("email", ""),
            first_name=data.get("first_name", ""),
            last_name=data.get("last_name", ""),
        )
    if data.get("id_token"):
        return verify_google_id_token(data["id_token"])
    return None


class GoogleOAuthLoginView(APIView):
    """Authenticate a customer via Google OAuth2 ID token (or guarded dev mock)."""

    permission_classes = [AllowAny]
    throttle_scope = "auth"

    def post(self, request):
        serializer = GoogleOAuthLoginSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        identity = _extract_google_identity(serializer.validated_data)
        if identity is None:
            return Response(
                {"detail": "Either id_token or dev_mock credentials are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user, created = authenticate_or_link_google_user(identity)
        refresh = issue_tokens_for_user(user)
        return Response(
            {
                "access": str(refresh.access_token),
                "refresh": str(refresh),
                "user": UserSerializer(user).data,
                "created": created,
                "linked_provider": "GOOGLE",
            },
            status=status.HTTP_200_OK,
        )


class GoogleOAuthLinkView(APIView):
    """Explicitly link Google OAuth2 to an already-authenticated customer account (Personal Cabinet)."""

    permission_classes = [IsAuthenticated]
    throttle_scope = "auth"

    def post(self, request):
        serializer = GoogleOAuthLoginSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        identity = _extract_google_identity(serializer.validated_data)
        if identity is None:
            return Response(
                {"detail": "Either id_token or dev_mock credentials are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        link_google_account_for_user(request.user, identity)
        refreshed_user = (
            User.objects.select_related("customer_profile")
            .prefetch_related("social_accounts")
            .get(pk=request.user.pk)
        )
        return Response(
            {
                "linked_provider": "GOOGLE",
                "user": UserSerializer(refreshed_user).data,
            },
            status=status.HTTP_200_OK,
        )


class MeView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = (
            User.objects.select_related("customer_profile")
            .prefetch_related("social_accounts")
            .get(pk=request.user.pk)
        )
        return Response(UserSerializer(user).data)


class StaffUserListCreateView(generics.ListCreateAPIView):
    """Supervisor endpoint to list and add Gate Managers and Check-in Managers."""

    permission_classes = [IsSupervisor]
    pagination_class = OptionalPageNumberPagination

    def get_queryset(self):
        return (
            User.objects.filter(
                role__in=[UserRole.GATE_MANAGER, UserRole.CHECKIN_MANAGER]
            )
            .select_related("customer_profile")
            .prefetch_related("social_accounts")
            .order_by("role", "email")
        )

    def get_serializer_class(self):
        if self.request.method == "POST":
            return StaffCreateSerializer
        return UserSerializer


class StaffUserDestroyView(generics.DestroyAPIView):
    """Supervisor endpoint to remove Gate Managers or Check-in Managers."""

    permission_classes = [IsSupervisor]

    def get_queryset(self):
        return User.objects.filter(role__in=[UserRole.GATE_MANAGER, UserRole.CHECKIN_MANAGER])
