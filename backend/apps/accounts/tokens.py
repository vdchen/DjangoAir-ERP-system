from django.contrib.auth.tokens import default_token_generator
from django.utils.encoding import force_bytes, force_str
from django.utils.http import urlsafe_base64_decode, urlsafe_base64_encode
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken
from rest_framework_simplejwt.tokens import RefreshToken

from .models import User


def issue_tokens_for_user(user: User) -> RefreshToken:
    """Issue a SimpleJWT RefreshToken carrying role/is_superuser claims for API & WS services."""
    refresh = RefreshToken.for_user(user)
    refresh["role"] = str(user.role)
    refresh["is_superuser"] = bool(user.is_superuser)
    return refresh


def build_password_setup_token(user: User) -> tuple[str, str]:
    """Generate a signed, one-time (uidb64, token) pair without running PBKDF2 or storing plaintext passwords."""
    uidb64 = urlsafe_base64_encode(force_bytes(user.pk))
    token = default_token_generator.make_token(user)
    return uidb64, token


def verify_password_setup_token(uidb64: str, token: str) -> User | None:
    """Validate a password setup/reset (uidb64, token) pair and return the active User or None."""
    try:
        user_id = force_str(urlsafe_base64_decode(uidb64))
        user = User.objects.filter(pk=user_id, is_active=True).first()
    except (ValueError, TypeError, OverflowError):
        return None
    if not user:
        return None
    if not default_token_generator.check_token(user, token):
        return None
    return user


def blacklist_all_user_tokens(user: User) -> int:
    """Blacklist all outstanding SimpleJWT refresh tokens belonging to `user`."""
    count = 0
    for outstanding in OutstandingToken.objects.filter(user=user):
        _, created = BlacklistedToken.objects.get_or_create(token=outstanding)
        if created:
            count += 1
    return count
