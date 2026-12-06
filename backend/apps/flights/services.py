from dataclasses import dataclass
from decimal import Decimal
from functools import partial

from django.db import transaction

from apps.integrations.events import publish_domain_event
from apps.integrations.exceptions import DomainValidationError, get_or_not_found
from apps.notifications.tasks import send_flight_cancellation_email

from .models import Flight, FlightStatus

CANCELLATION_RESOLUTION_MODES = frozenset({"REFUND", "PASSENGER_CHOICE"})


class FlightAlreadyCancelledError(Exception):
    """Raised when a Supervisor attempts to cancel a flight that is already cancelled."""


@dataclass
class FlightCancellationResult:
    flight: Flight
    refunded_bookings: int
    disrupted_tickets: int = 0
    resolution_mode: str = "REFUND"


def _ticket_gross(ticket) -> Decimal:
    return (ticket.base_fare + ticket.options_total + ticket.luggage_fee).quantize(Decimal("0.01"))


def _distribute_leg_refund(tickets: list, total_refund: Decimal) -> list[Decimal]:
    """Split a leg refund proportionally across target tickets with zero cent drift."""
    if not tickets or total_refund <= Decimal("0.00"):
        return [Decimal("0.00") for _ in tickets]
    gross_values = [_ticket_gross(t) for t in tickets]
    gross_sum = sum(gross_values, Decimal("0.00"))
    shares: list[Decimal] = []
    allocated = Decimal("0.00")
    for idx, g in enumerate(gross_values):
        if idx == len(gross_values) - 1:
            share = max(total_refund - allocated, Decimal("0.00")).quantize(Decimal("0.01"))
        elif gross_sum > Decimal("0.00"):
            share = (total_refund * g / gross_sum).quantize(Decimal("0.01"))
        else:
            share = (total_refund / Decimal(len(gross_values))).quantize(Decimal("0.01"))
        allocated += share
        shares.append(share)
    return shares


@transaction.atomic
def cancel_flight_and_refund(
    flight_pk, *, resolution_mode: str = "REFUND"
) -> FlightCancellationResult:
    """Atomically cancel a flight in REFUND (default) or PASSENGER_CHOICE (DISRUPTED) mode.

    - `REFUND` (default): issues prorated per-leg refunds (real async Stripe refund for Stripe
      payments, cabinet balance credit for emulated/balance payments), marks tickets CANCELLED
      with `disruption_resolution=REFUNDED` (permanently blocking complimentary $0 Copilot rebooking),
      rejects pending Copilot proposals on those tickets, and transitions round-trip bookings with
      active remaining legs to `PARTIALLY_CANCELLED`.
    - `PASSENGER_CHOICE`: marks affected paid/checked-in tickets `TicketStatus.DISRUPTED` with
      `disruption_resolution=NONE` (no refund issued yet), allowing passengers to choose EITHER
      complimentary $0 Copilot rebooking OR a 100% leg refund via `/claim-refund/` (never both).
    """
    from apps.bookings.models import (
        Booking,
        BookingStatus,
        DisruptionResolution,
        Ticket,
        TicketStatus,
    )
    from apps.copilot.models import ProposalStatus, RebookingProposal
    from apps.loyalty.services import (
        refund_redeemed_miles_for_booking,
        reverse_accrued_miles_for_booking,
    )
    from apps.payments.services import (
        get_booking_remaining_refundable_amount,
        initiate_payment_refund,
    )

    mode = (resolution_mode or "REFUND").strip().upper()
    if mode not in CANCELLATION_RESOLUTION_MODES:
        raise DomainValidationError(
            {
                "resolution_mode": (
                    "Invalid resolution_mode. Expected 'REFUND' or 'PASSENGER_CHOICE'."
                )
            }
        )

    # Canonical lock hierarchy: Flight -> Booking (ORDER BY id) -> Ticket (ORDER BY id) -> Payment -> RebookingProposal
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
        Booking.objects.filter(
            tickets__flight=flight,
            tickets__status__in=[
                TicketStatus.RESERVED,
                TicketStatus.PAID,
                TicketStatus.CHECKED_IN,
            ],
        )
        .exclude(status=BookingStatus.CANCELLED)
        .values_list("id", flat=True)
        .distinct()
    )
    affected_bookings = list(
        Booking.objects.select_for_update(of=("self",))
        .filter(pk__in=affected_booking_ids)
        .select_related("user")
        .order_by("id")
    )

    refunded_count = 0
    disrupted_tickets_count = 0
    emails_to_send: list[tuple[str, str, str, str, str, str]] = []

    for booking in affected_bookings:
        non_cancelled_tickets = list(
            Ticket.objects.select_for_update(of=("self",))
            .filter(booking=booking)
            .exclude(status=TicketStatus.CANCELLED)
            .order_by("id")
        )
        cancelled_leg_tickets = [t for t in non_cancelled_tickets if t.flight_id == flight.id]
        remaining_leg_tickets = [t for t in non_cancelled_tickets if t.flight_id != flight.id]
        if not cancelled_leg_tickets:
            continue

        all_legs_cancelled = len(remaining_leg_tickets) == 0
        is_paid_booking = booking.status in (
            BookingStatus.PAID,
            BookingStatus.PARTIALLY_CANCELLED,
        )

        if mode == "PASSENGER_CHOICE" and is_paid_booking:
            # Mark paid/checked-in tickets on this flight DISRUPTED without issuing a refund yet
            paid_leg_tickets = [
                t
                for t in cancelled_leg_tickets
                if t.status in (TicketStatus.PAID, TicketStatus.CHECKED_IN)
            ]
            unpaid_leg_tickets = [
                t for t in cancelled_leg_tickets if t.status == TicketStatus.RESERVED
            ]
            if paid_leg_tickets:
                Ticket.objects.filter(pk__in=[t.pk for t in paid_leg_tickets]).update(
                    status=TicketStatus.DISRUPTED,
                    disruption_resolution=DisruptionResolution.NONE,
                )
                disrupted_tickets_count += len(paid_leg_tickets)
            if unpaid_leg_tickets:
                Ticket.objects.filter(pk__in=[t.pk for t in unpaid_leg_tickets]).update(
                    status=TicketStatus.CANCELLED
                )

            emails_to_send.append(
                (
                    booking.contact_email,
                    flight.flight_number,
                    booking.booking_reference,
                    "0.00",
                    "none",
                    "PASSENGER_CHOICE",
                )
            )
            continue

        # Default REFUND mode (or unpaid RESERVED booking in either mode)
        # SEC-6: Count REBOOKED sibling legs as consumed value so they cannot be double-refunded
        rebooked_siblings = list(
            Ticket.objects.filter(
                booking=booking, disruption_resolution=DisruptionResolution.REBOOKED
            )
        )
        has_rebooked_siblings = len(rebooked_siblings) > 0
        rebooked_gross = sum((_ticket_gross(t) for t in rebooked_siblings), Decimal("0.00"))

        cancelled_gross = sum((_ticket_gross(t) for t in cancelled_leg_tickets), Decimal("0.00"))
        total_active_gross = sum((_ticket_gross(t) for t in non_cancelled_tickets), Decimal("0.00"))
        denominator_gross = total_active_gross + rebooked_gross
        full_booking_refundable = all_legs_cancelled and not has_rebooked_siblings
        proportion = (
            Decimal("1.00")
            if full_booking_refundable or denominator_gross <= Decimal("0.00")
            else (cancelled_gross / denominator_gross)
        )

        refund_amount = Decimal("0.00")
        refund_destination = "cabinet_balance"
        if is_paid_booking:
            remaining_cash = get_booking_remaining_refundable_amount(booking)
            if remaining_cash <= Decimal("0.00"):
                # Legacy fallback when booking was marked PAID directly in tests without Payment rows
                base_total = booking.total_amount
                refund_amount = (
                    base_total.quantize(Decimal("0.01"))
                    if full_booking_refundable
                    else (base_total * proportion).quantize(Decimal("0.01"))
                )
            elif full_booking_refundable:
                refund_amount = remaining_cash
            else:
                refund_amount = min(
                    remaining_cash,
                    (remaining_cash * proportion).quantize(Decimal("0.01")),
                )

            if refund_amount > Decimal("0.00"):
                _refunds, refund_destination = initiate_payment_refund(
                    booking=booking,
                    amount=refund_amount,
                    reason=f"Involuntary cancellation of flight {flight.flight_number}",
                    idempotency_seed=f"cancel-{flight.id}-{booking.id}",
                )
            reverse_accrued_miles_for_booking(booking, proportion=proportion)
            refunded_count += 1

        ticket_shares = _distribute_leg_refund(cancelled_leg_tickets, refund_amount)
        for tkt, share in zip(cancelled_leg_tickets, ticket_shares, strict=True):
            tkt.status = TicketStatus.CANCELLED
            tkt.disruption_resolution = (
                DisruptionResolution.REFUNDED if is_paid_booking else DisruptionResolution.NONE
            )
            tkt.refunded_amount = share
            tkt.save(update_fields=["status", "disruption_resolution", "refunded_amount"])

        # Reject any pending Copilot rebooking proposals on the refunded/cancelled tickets
        RebookingProposal.objects.filter(
            original_ticket_id__in=[t.id for t in cancelled_leg_tickets],
            status=ProposalStatus.PENDING_CONFIRMATION,
        ).update(status=ProposalStatus.REJECTED)

        if all_legs_cancelled:
            if booking.miles_redeemed > 0 and not has_rebooked_siblings:
                refund_redeemed_miles_for_booking(booking)
            booking.status = BookingStatus.CANCELLED
            booking.save(update_fields=["status"])
        else:
            # Round-trip partial cancellation: mark booking PARTIALLY_CANCELLED while keeping
            # remaining return leg PAID and active (reducing remaining subtotal/total)
            remaining_subtotal = sum(
                (_ticket_gross(t) for t in remaining_leg_tickets), Decimal("0.00")
            ).quantize(Decimal("0.01"))
            booking.status = BookingStatus.PARTIALLY_CANCELLED
            booking.subtotal_amount = remaining_subtotal
            booking.total_amount = max(
                booking.total_amount - refund_amount, Decimal("0.00")
            ).quantize(Decimal("0.01"))
            booking.save(update_fields=["status", "subtotal_amount", "total_amount"])

        emails_to_send.append(
            (
                booking.contact_email,
                flight.flight_number,
                booking.booking_reference,
                str(refund_amount),
                refund_destination,
                "REFUND",
            )
        )

    # Enqueue Celery emails strictly after PostgreSQL transaction commits (ADR-002)
    for recipient, fnum, bref, ref_amt, ref_dest, r_mode in emails_to_send:
        transaction.on_commit(
            partial(
                send_flight_cancellation_email.delay,
                recipient=recipient,
                flight_number=fnum,
                booking_reference=bref,
                refund_amount=ref_amt,
                refund_destination=ref_dest,
                resolution_mode=r_mode,
            )
        )

    publish_domain_event(
        "flight.cancelled",
        {
            "flight_id": str(flight.id),
            "flight_number": flight.flight_number,
            "resolution_mode": mode,
            "refunded_bookings": refunded_count,
            "disrupted_tickets": disrupted_tickets_count,
        },
    )
    return FlightCancellationResult(
        flight=flight,
        refunded_bookings=refunded_count,
        disrupted_tickets=disrupted_tickets_count,
        resolution_mode=mode,
    )
