from dataclasses import dataclass
from decimal import Decimal
from functools import partial

from django.db import transaction

from apps.accounts.models import CustomerProfile
from apps.integrations.events import publish_domain_event
from apps.integrations.exceptions import get_or_not_found
from apps.notifications.tasks import send_flight_cancellation_email

from .models import Flight, FlightStatus


class FlightAlreadyCancelledError(Exception):
    """Raised when a Supervisor attempts to cancel a flight that is already cancelled."""


@dataclass
class FlightCancellationResult:
    flight: Flight
    refunded_bookings: int


def _ticket_gross(ticket) -> Decimal:
    return (ticket.base_fare + ticket.options_total + ticket.luggage_fee).quantize(Decimal("0.01"))


@transaction.atomic
def cancel_flight_and_refund(flight_pk) -> FlightCancellationResult:
    """Atomically cancel a flight, issue prorated per-leg refunds, and enqueue emails post-commit."""
    from apps.bookings.models import Booking, BookingStatus, Ticket, TicketStatus
    from apps.loyalty.services import (
        refund_redeemed_miles_for_booking,
        reverse_accrued_miles_for_booking,
    )
    from apps.payments.models import PaymentStatus

    # Canonical lock hierarchy: Flight -> Booking (ORDER BY id) -> Ticket (ORDER BY id)
    flight = get_or_not_found(
        Flight.objects.select_for_update(of=("self",)),
        detail="Flight not found.",
        pk=flight_pk,
    )
    if flight.status == FlightStatus.CANCELLED:
        raise FlightAlreadyCancelledError("Flight is already cancelled.")

    flight.status = FlightStatus.CANCELLED
    flight.save(update_fields=["status"])

    affected_booking_ids = sorted(
        Booking.objects.filter(tickets__flight=flight)
        .exclude(status=BookingStatus.CANCELLED)
        .values_list("id", flat=True)
        .distinct()
    )
    affected_bookings = list(
        Booking.objects.select_for_update(of=("self",))
        .filter(pk__in=affected_booking_ids)
        .select_related("user")
        .prefetch_related("payments")
        .order_by("id")
    )

    refunded_count = 0
    emails_to_send: list[tuple[str, str, str, str]] = []

    for booking in affected_bookings:
        active_tickets = list(
            Ticket.objects.select_for_update(of=("self",))
            .filter(booking=booking)
            .exclude(status=TicketStatus.CANCELLED)
            .order_by("id")
        )
        cancelled_leg_tickets = [t for t in active_tickets if t.flight_id == flight.id]
        remaining_leg_tickets = [t for t in active_tickets if t.flight_id != flight.id]
        if not cancelled_leg_tickets:
            continue

        all_legs_cancelled = len(remaining_leg_tickets) == 0
        cancelled_gross = sum((_ticket_gross(t) for t in cancelled_leg_tickets), Decimal("0.00"))
        total_active_gross = sum((_ticket_gross(t) for t in active_tickets), Decimal("0.00"))
        proportion = (
            Decimal("1.00")
            if all_legs_cancelled or total_active_gross <= Decimal("0.00")
            else (cancelled_gross / total_active_gross)
        )

        refund_amount = Decimal("0.00")
        if booking.status == BookingStatus.PAID:
            if all_legs_cancelled:
                refund_amount = booking.total_amount.quantize(Decimal("0.01"))
            else:
                refund_amount = (booking.total_amount * proportion).quantize(Decimal("0.01"))

            profile, _ = CustomerProfile.objects.get_or_create(user=booking.user)
            if refund_amount > Decimal("0.00"):
                profile.credit(refund_amount)
            if all_legs_cancelled:
                booking.payments.filter(status=PaymentStatus.SUCCEEDED).update(
                    status=PaymentStatus.REFUNDED
                )
            reverse_accrued_miles_for_booking(booking, proportion=proportion)
            refunded_count += 1

        Ticket.objects.filter(pk__in=[t.pk for t in cancelled_leg_tickets]).update(
            status=TicketStatus.CANCELLED
        )

        if all_legs_cancelled:
            if booking.miles_redeemed > 0:
                refund_redeemed_miles_for_booking(booking)
            booking.status = BookingStatus.CANCELLED
            booking.save(update_fields=["status"])
        else:
            # Round-trip partial cancellation: keep booking PAID and remaining leg active,
            # reducing booking total_amount by the already-refunded leg share
            remaining_subtotal = sum(
                (_ticket_gross(t) for t in remaining_leg_tickets), Decimal("0.00")
            ).quantize(Decimal("0.01"))
            booking.subtotal_amount = remaining_subtotal
            booking.total_amount = max(
                booking.total_amount - refund_amount, Decimal("0.00")
            ).quantize(Decimal("0.01"))
            booking.save(update_fields=["subtotal_amount", "total_amount"])

        emails_to_send.append(
            (
                booking.contact_email,
                flight.flight_number,
                booking.booking_reference,
                str(refund_amount),
            )
        )

    # Enqueue Celery emails strictly after PostgreSQL transaction commits
    for recipient, fnum, bref, ref_amt in emails_to_send:
        transaction.on_commit(
            partial(
                send_flight_cancellation_email.delay,
                recipient=recipient,
                flight_number=fnum,
                booking_reference=bref,
                refund_amount=ref_amt,
            )
        )

    publish_domain_event(
        "flight.cancelled",
        {
            "flight_id": str(flight.id),
            "flight_number": flight.flight_number,
            "refunded_bookings": refunded_count,
        },
    )
    return FlightCancellationResult(flight=flight, refunded_bookings=refunded_count)
