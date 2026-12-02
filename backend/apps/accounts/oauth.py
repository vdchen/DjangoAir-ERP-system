from dataclasses import dataclass

from django.conf import settings
from django.db import transaction
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token as google_id_token

from apps.integrations.exceptions import (
    DomainAuthenticationError as AuthenticationFailed,
)
from apps.integrations.exceptions import (
    DomainConflictError,
)
from apps.integrations.exceptions import (
    DomainValidationError as ValidationError,
)

from .models import CustomerProfile, SocialAccount, SocialProvider, User, UserRole

ALLOWED_GOOGLE_ISSUERS = frozenset({"accounts.google.com", "https://accounts.google.com"})


class GoogleAccountLinkConflictError(DomainConflictError):
    """Raised when unauthenticated Google login matches an existing password-protected account (OWASP H-5)."""

    def __init__(
        self,
        detail: str = (
            "An account with this email already exists with a password. "
            "Sign in with your password and link Google from your Personal Cabinet."
        ),
    ) -> None:
        super().__init__(detail, status_code=409)


@dataclass
class GoogleIdentity:
    uid: str
    email: str
    first_name: str
    last_name: str
    picture: str = ""
    is_mock: bool = False


def verify_google_id_token(id_token_str: str) -> GoogleIdentity:
    """Verify a real Google OAuth2 ID token locally via Google JWKS (no /tokeninfo query-string leak)."""
    if not settings.GOOGLE_OAUTH_CLIENT_ID:
        raise ValidationError(
            {"detail": "Google OAuth2 client ID is not configured on this server."}
        )
    if not id_token_str or not id_token_str.strip():
        raise AuthenticationFailed("Invalid or empty Google ID token.")

    try:
        payload = google_id_token.verify_oauth2_token(
            id_token_str,
            google_requests.Request(),
            audience=settings.GOOGLE_OAUTH_CLIENT_ID,
        )
    except ValueError as exc:
        raise AuthenticationFailed("Invalid or expired Google ID token.") from exc
    except Exception as exc:
        raise AuthenticationFailed("Unable to verify Google ID token.") from exc

    issuer = (payload.get("iss") or "").strip()
    if issuer not in ALLOWED_GOOGLE_ISSUERS:
        raise AuthenticationFailed("Invalid Google token issuer.")
    if payload.get("aud") != settings.GOOGLE_OAUTH_CLIENT_ID:
        raise AuthenticationFailed("Google token audience mismatch.")
    email_verified = payload.get("email_verified")
    if email_verified is not True and str(email_verified).lower() != "true":
        raise AuthenticationFailed("Google account email is not verified.")

    email = (payload.get("email") or "").strip().lower()
    uid = (payload.get("sub") or "").strip()
    if not email or not uid:
        raise AuthenticationFailed("Google token missing required identity fields.")

    return GoogleIdentity(
        uid=uid,
        email=email,
        first_name=str(payload.get("given_name") or ""),
        last_name=str(payload.get("family_name") or ""),
        picture=str(payload.get("picture") or ""),
        is_mock=False,
    )


def verify_dev_mock_google_identity(
    *, email: str, first_name: str = "", last_name: str = ""
) -> GoogleIdentity:
    """Allow local development and E2E testing of Google sign-in without external OAuth secrets."""
    if not settings.GOOGLE_OAUTH_DEV_MOCK_ENABLED:
        raise AuthenticationFailed("Development Google OAuth mock is disabled in this environment.")
    normalized = (email or "").strip().lower()
    if not normalized or "@" not in normalized:
        raise ValidationError({"email": "Valid email address is required for Google sign-in."})
    return GoogleIdentity(
        uid=f"mock-google-{normalized}",
        email=normalized,
        first_name=first_name.strip() or normalized.split("@")[0].title(),
        last_name=last_name.strip() or "Traveler",
        is_mock=True,
    )


@transaction.atomic
def authenticate_or_link_google_user(identity: GoogleIdentity) -> tuple[User, bool]:
    """Authenticate an existing Google link, create a new Google customer, or refuse pre-hijacking password accounts."""
    existing_link = (
        SocialAccount.objects.select_related("user")
        .filter(provider=SocialProvider.GOOGLE, provider_uid=identity.uid)
        .first()
    )
    if existing_link:
        linked_user = existing_link.user
        if not linked_user.is_active:
            raise AuthenticationFailed("Account is disabled.")
        if linked_user.role != UserRole.CUSTOMER or linked_user.is_staff or linked_user.is_superuser:
            raise AuthenticationFailed("Google sign-in is only available for customer accounts.")
        return linked_user, False

    existing_user = User.objects.filter(email__iexact=identity.email).first()
    created = False
    if existing_user is None:
        user = User.objects.create_user(
            email=identity.email,
            password=None,
            first_name=identity.first_name,
            last_name=identity.last_name,
            role=UserRole.CUSTOMER,
        )
        created = True
    else:
        user = existing_user
        if not user.is_active:
            raise AuthenticationFailed("Account is disabled.")
        if user.role != UserRole.CUSTOMER or user.is_staff or user.is_superuser:
            raise AuthenticationFailed("Google sign-in is only available for customer accounts.")
        # OWASP H-5 (Q5=A): Refuse silent auto-link onto existing password-protected accounts
        if user.has_usable_password():
            raise GoogleAccountLinkConflictError()
        CustomerProfile.objects.get_or_create(user=user)

    SocialAccount.objects.update_or_create(
        provider=SocialProvider.GOOGLE,
        provider_uid=identity.uid,
        defaults={
            "user": user,
            "extra_data": {
                "email": identity.email,
                "picture": identity.picture,
                "mock": identity.is_mock,
            },
        },
    )
    return user, created


@transaction.atomic
def link_google_account_for_user(user: User, identity: GoogleIdentity) -> SocialAccount:
    """Explicitly link a verified Google identity to an already-authenticated customer account."""
    if not user.is_active:
        raise AuthenticationFailed("Account is disabled.")
    if user.role != UserRole.CUSTOMER or user.is_staff or user.is_superuser:
        raise AuthenticationFailed("Google account linking is only available for customer accounts.")
    if user.email.strip().lower() != identity.email.strip().lower():
        raise ValidationError(
            {"detail": "Google account email must match your logged-in DjangoAir account email."}
        )

    existing_link = SocialAccount.objects.filter(
        provider=SocialProvider.GOOGLE, provider_uid=identity.uid
    ).first()
    if existing_link and existing_link.user_id != user.id:
        raise GoogleAccountLinkConflictError(
            detail="This Google account is already linked to another DjangoAir user."
        )

    CustomerProfile.objects.get_or_create(user=user)
    social, _ = SocialAccount.objects.update_or_create(
        provider=SocialProvider.GOOGLE,
        provider_uid=identity.uid,
        defaults={
            "user": user,
            "extra_data": {
                "email": identity.email,
                "picture": identity.picture,
                "mock": identity.is_mock,
            },
        },
    )
    return social
