from django.core.signing import BadSignature, SignatureExpired, TimestampSigner

from apps.accounts.models import UserRole

BOOKING_ACCESS_TOKEN_SALT = "djangoair-booking-access"
DEFAULT_BOOKING_ACCESS_TOKEN_MAX_AGE = 86400  # 24 hours


def make_booking_access_token(booking_reference: str) -> str:
    """Create an HMAC-signed, time-limited guest access token scoped to a booking_reference."""
    signer = TimestampSigner(salt=BOOKING_ACCESS_TOKEN_SALT)
    return signer.sign(booking_reference.strip().upper())


def verify_booking_access_token(
    token: str | None,
    booking_reference: str,
    *,
    max_age: int = DEFAULT_BOOKING_ACCESS_TOKEN_MAX_AGE,
) -> bool:
    """Verify an HMAC-signed guest access token against the expected booking_reference."""
    if not token or not booking_reference:
        return False
    signer = TimestampSigner(salt=BOOKING_ACCESS_TOKEN_SALT)
    try:
        unsigned = signer.unsign(token.strip(), max_age=max_age)
    except (BadSignature, SignatureExpired):
        return False
    return unsigned == booking_reference.strip().upper()


def extract_booking_access_token(request) -> str | None:
    """Read optional guest access token from header or query parameter."""
    header_tok = request.headers.get("X-Booking-Access-Token")
    if header_tok:
        return str(header_tok).strip()
    query_params = getattr(request, "query_params", None) or getattr(request, "GET", {})
    query_tok = query_params.get("access_token")
    return str(query_tok).strip() if query_tok else None


def can_access_booking(request, booking) -> bool:
    """Authorize booking/invoice access for owner, Gate Manager+, or valid signed guest token."""
    user = getattr(request, "user", None)
    if user and user.is_authenticated:
        if booking.user_id == user.id:
            return True
        if user.has_min_staff_role(UserRole.GATE_MANAGER):
            return True
    token = extract_booking_access_token(request)
    return verify_booking_access_token(token, booking.booking_reference)
