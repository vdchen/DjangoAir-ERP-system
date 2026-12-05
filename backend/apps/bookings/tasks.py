from datetime import timedelta

from celery import shared_task
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.integrations.events import publish_domain_event
from apps.integrations.metrics import BOOKINGS_EXPIRED_TOTAL

from .models import Booking, BookingStatus, TicketStatus


@shared_task(name="bookings.expire_unpaid_bookings")
def expire_unpaid_bookings(ttl_minutes: int | None = None) -> dict:
    """Celery Beat task auto-expiring unpaid RESERVED bookings older than 15 minutes and refunding redeemed miles."""
    from apps.loyalty.services import refund_redeemed_miles_for_booking
    from apps.payments.models import Payment, PaymentStatus

    effective_ttl = (
        ttl_minutes
        if ttl_minutes is not None
        else int(getattr(settings, "UNPAID_BOOKING_TTL_MINUTES", 15))
    )
    now = timezone.now()
    cutoff = now - timedelta(minutes=effective_ttl)
    recent_payment_cutoff = now - timedelta(minutes=5)
    expired_refs: list[str] = []
    miles_refunded_total = 0

    with transaction.atomic():
        stale_bookings = list(
            Booking.objects.select_for_update(of=("self",), skip_locked=True)
            .filter(status=BookingStatus.RESERVED, created_at__lt=cutoff)
            .order_by("id")
        )
        for booking in stale_bookings:
            if Payment.objects.filter(
                booking=booking,
                status=PaymentStatus.PENDING,
                created_at__gte=recent_payment_cutoff,
            ).exists():
                continue
            booking.status = BookingStatus.CANCELLED
            booking.save(update_fields=["status"])
            booking.tickets.exclude(status=TicketStatus.CANCELLED).update(
                status=TicketStatus.CANCELLED
            )
            if booking.miles_redeemed > 0:
                miles_refunded_total += refund_redeemed_miles_for_booking(booking)
            expired_refs.append(booking.booking_reference)
            BOOKINGS_EXPIRED_TOTAL.inc()
            publish_domain_event(
                "booking.expired",
                {
                    "booking_reference": booking.booking_reference,
                    "ttl_minutes": effective_ttl,
                },
            )

    return {
        "expired_count": len(expired_refs),
        "booking_references": expired_refs,
        "miles_refunded": miles_refunded_total,
    }
