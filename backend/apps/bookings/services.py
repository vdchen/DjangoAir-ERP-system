import logging
from decimal import Decimal
from functools import partial
from http import HTTPStatus

from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.accounts.models import CustomerProfile, User, UserRole
from apps.fleet.models import AirplaneSeatConfig
from apps.flights.models import Flight, FlightStatus, Option
from apps.flights.seat_map import SeatHoldConflictError, verify_and_pick_seats
from apps.integrations.events import publish_domain_event
from apps.integrations.exceptions import DomainError
from apps.integrations.exceptions import DomainValidationError as ValidationError

from .models import (
    AddedStage,
    Booking,
    BookingStatus,
    Discount,
    DisruptionResolution,
    Passenger,
    Ticket,
    TicketOption,
    TicketStatus,
    generate_booking_reference,
    generate_ticket_code,
)

logger = logging.getLogger(__name__)


def _safe_delete_cache_keys(keys: list[str]) -> None:
    """Release Redis seat-hold keys after DB commit without failing the HTTP response on cache blip."""
    try:
        cache.delete_many(keys)
    except Exception:
        logger.warning("Failed releasing %d seat hold cache key(s) post-commit", len(keys), exc_info=True)


def _create_booking_with_retry(**kwargs) -> Booking:
    """Create a Booking row retrying random booking_reference collisions cleanly via savepoint."""
    for _attempt in range(5):
        try:
            with transaction.atomic():
                return Booking.objects.create(
                    booking_reference=generate_booking_reference(),
                    **kwargs,
                )
        except IntegrityError:
            continue
    raise ValidationError({"booking": "Unable to allocate a unique booking reference. Please retry."})


def _create_ticket_with_retry(**kwargs) -> Ticket:
    """Create a Ticket row retrying random ticket_code collisions while surfacing seat conflicts."""
    for _attempt in range(5):
        try:
            with transaction.atomic():
                return Ticket.objects.create(
                    ticket_code=generate_ticket_code(),
                    **kwargs,
                )
        except IntegrityError as exc:
            # Only retry on ticket_code collision; re-raise seat uniqueness conflicts immediately
            if "ticket_code" not in str(exc).lower() and Ticket.objects.filter(
                flight=kwargs["flight"], seat_number=kwargs["seat_number"]
            ).exclude(status=TicketStatus.CANCELLED).exists():
                raise ValidationError(
                    {"seat_number": f"Seat {kwargs['seat_number']} is already taken."}
                ) from exc
            continue
    raise ValidationError({"ticket": "Unable to allocate a unique ticket code. Please retry."})


def _validate_leg_and_pick_seats(
    *,
    flight: Flight,
    seat_type_id,
    passengers_count: int,
    requested_seats: list[str | None],
    hold_token: str | None,
    leg_label: str,
) -> tuple[AirplaneSeatConfig, list[str], list[str]]:
    from apps.fleet.models import AirplaneOperationalStatus

    if flight.status != FlightStatus.SCHEDULED:
        raise ValidationError({leg_label: "This flight is not open for booking."})
    if flight.airplane.operational_status == AirplaneOperationalStatus.GROUNDED:
        raise ValidationError(
            {
                leg_label: (
                    f"Aircraft {flight.airplane.registration_number} is currently grounded for maintenance."
                )
            }
        )

    try:
        seat_config = AirplaneSeatConfig.objects.select_related("seat_type").get(
            airplane=flight.airplane, seat_type_id=seat_type_id
        )
    except AirplaneSeatConfig.DoesNotExist as exc:
        raise ValidationError({"seat_type": "Seat type not configured on this airplane."}) from exc

    booked_count = (
        Ticket.objects.filter(flight=flight, seat_type_id=seat_type_id)
        .exclude(status=TicketStatus.CANCELLED)
        .count()
    )
    available = seat_config.seat_count - booked_count
    if available < passengers_count:
        raise ValidationError(
            {
                "passengers": (
                    f"Only {max(available, 0)} seat(s) remaining in {seat_config.seat_type.name}."
                )
            }
        )

    try:
        assigned, keys_to_release = verify_and_pick_seats(
            flight=flight,
            seat_type_id=str(seat_type_id),
            requested_seats=requested_seats,
            hold_token=hold_token,
        )
    except SeatHoldConflictError as exc:
        raise ValidationError({"seat_number": str(exc)}) from exc

    return seat_config, assigned, keys_to_release


@transaction.atomic
def create_booking(
    *,
    flight_id,
    seat_type_id,
    contact_email: str,
    passengers_data: list[dict],
    option_ids: list | None = None,
    discount_code: str | None = None,
    authenticated_user: User | None = None,
    return_flight_id=None,
    return_seat_type_id=None,
    hold_token: str | None = None,
    return_hold_token: str | None = None,
    redeem_miles: int = 0,
) -> Booking:
    from apps.loyalty.services import redeem_miles_for_booking, user_meets_loyalty_tier

    if not passengers_data:
        raise ValidationError({"passengers": "At least one passenger is required."})

    if return_flight_id and str(return_flight_id) == str(flight_id):
        raise ValidationError({"return_flight_id": "Return flight must differ from outbound flight."})

    # Acquire row-level locks strictly on Flight rows (of=("self",)) in deterministic UUID order
    # so Airport / Airplane joined rows are never locked or deadlocked across opposite routes.
    lock_ids = sorted({str(flight_id), *([str(return_flight_id)] if return_flight_id else [])})
    locked_flights = {
        str(f.id): f
        for f in Flight.objects.select_for_update(of=("self",))
        .select_related("airplane", "origin", "destination")
        .prefetch_related("airplane__seat_configs__seat_type")
        .filter(pk__in=lock_ids)
        .order_by("id")
    }
    if str(flight_id) not in locked_flights:
        raise ValidationError({"flight_id": "Outbound flight not found."})
    flight = locked_flights[str(flight_id)]

    return_flight: Flight | None = None
    if return_flight_id:
        if str(return_flight_id) not in locked_flights:
            raise ValidationError({"return_flight_id": "Return flight not found."})
        return_flight = locked_flights[str(return_flight_id)]
        if return_flight.departure_time <= flight.departure_time:
            raise ValidationError(
                {"return_flight_id": "Return flight must depart after the outbound flight."}
            )

    outbound_requests = [pdata.get("seat_number") for pdata in passengers_data]
    seat_config, outbound_seats, release_keys = _validate_leg_and_pick_seats(
        flight=flight,
        seat_type_id=seat_type_id,
        passengers_count=len(passengers_data),
        requested_seats=outbound_requests,
        hold_token=hold_token,
        leg_label="flight",
    )

    return_seat_config: AirplaneSeatConfig | None = None
    return_seats: list[str] = []
    if return_flight is not None:
        effective_ret_seat_type = return_seat_type_id or seat_type_id
        ret_requests = [pdata.get("return_seat_number") for pdata in passengers_data]
        return_seat_config, return_seats, ret_release_keys = _validate_leg_and_pick_seats(
            flight=return_flight,
            seat_type_id=effective_ret_seat_type,
            passengers_count=len(passengers_data),
            requested_seats=ret_requests,
            hold_token=return_hold_token or hold_token,
            leg_label="return_flight",
        )
        release_keys.extend(ret_release_keys)

    discount = None
    if discount_code:
        normalized_code = discount_code.strip().upper()
        try:
            discount = Discount.objects.get(code=normalized_code)
        except Discount.DoesNotExist as exc:
            raise ValidationError({"discount_code": "Invalid discount code."}) from exc
        if not discount.is_valid_now():
            raise ValidationError({"discount_code": "Discount code has expired or is inactive."})

    # C-4: Safe account binding — never let staff or anonymous callers spoof/debit another customer's account
    email_normalized = contact_email.strip().lower()
    is_authenticated_customer = bool(
        authenticated_user
        and authenticated_user.is_authenticated
        and authenticated_user.role == UserRole.CUSTOMER
    )
    if is_authenticated_customer:
        assert authenticated_user is not None
        user = authenticated_user
        tier_subject: User | None = authenticated_user
    else:
        existing_user = User.objects.filter(email=email_normalized).first()
        if existing_user is not None:
            if (
                existing_user.role != UserRole.CUSTOMER
                or existing_user.is_staff
                or existing_user.is_superuser
            ):
                raise ValidationError(
                    {"contact_email": "Cannot create a guest booking using a staff account email."}
                )
            user = existing_user
        else:
            user = User.objects.create_user(
                email=email_normalized,
                password=None,
                first_name=passengers_data[0].get("first_name", ""),
                last_name=passengers_data[0].get("last_name", ""),
                role=UserRole.CUSTOMER,
            )
        CustomerProfile.objects.get_or_create(user=user)
        # Never evaluate loyalty tier promos against an unauthenticated contact_email lookup
        tier_subject = None

    if discount and discount.min_loyalty_tier and not user_meets_loyalty_tier(
        tier_subject, discount.min_loyalty_tier
    ):
        raise ValidationError(
            {
                "discount_code": (
                    f"Promo code {discount.code} requires {discount.min_loyalty_tier} loyalty tier or higher."
                )
            }
        )

    selected_options = list(Option.objects.filter(id__in=(option_ids or []), is_active=True))
    options_sum = sum((opt.price for opt in selected_options), Decimal("0.00")).quantize(
        Decimal("0.01")
    )
    unit_base_fare = (flight.base_price * seat_config.seat_type.price_multiplier).quantize(
        Decimal("0.01")
    )

    booking = _create_booking_with_retry(
        user=user,
        contact_email=email_normalized,
        discount=discount,
        status=BookingStatus.RESERVED,
    )

    passengers: list[Passenger] = []
    for idx, pdata in enumerate(passengers_data):
        passenger = Passenger.objects.create(
            first_name=pdata["first_name"],
            last_name=pdata["last_name"],
            document_number=pdata["document_number"],
            date_of_birth=pdata.get("date_of_birth"),
        )
        passengers.append(passenger)
        ticket = _create_ticket_with_retry(
            booking=booking,
            flight=flight,
            passenger=passenger,
            seat_type=seat_config.seat_type,
            seat_number=outbound_seats[idx],
            base_fare=unit_base_fare,
            options_total=options_sum,
            status=TicketStatus.RESERVED,
        )
        for opt in selected_options:
            TicketOption.objects.create(
                ticket=ticket,
                option=opt,
                quantity=1,
                unit_price=opt.price,
                added_stage=AddedStage.BOOKING,
            )

    if return_flight is not None and return_seat_config is not None:
        return_base_fare = (
            return_flight.base_price * return_seat_config.seat_type.price_multiplier
        ).quantize(Decimal("0.01"))
        for idx, passenger in enumerate(passengers):
            ret_ticket = _create_ticket_with_retry(
                booking=booking,
                flight=return_flight,
                passenger=passenger,
                seat_type=return_seat_config.seat_type,
                seat_number=return_seats[idx],
                base_fare=return_base_fare,
                options_total=options_sum,
                status=TicketStatus.RESERVED,
            )
            for opt in selected_options:
                TicketOption.objects.create(
                    ticket=ret_ticket,
                    option=opt,
                    quantity=1,
                    unit_price=opt.price,
                    added_stage=AddedStage.BOOKING,
                )

    if release_keys:
        transaction.on_commit(partial(_safe_delete_cache_keys, list(release_keys)))

    booking.recalculate_totals()

    if redeem_miles > 0:
        # C-4: Strictly require authenticated CUSTOMER redeeming their own loyalty account
        if not is_authenticated_customer or authenticated_user is None or authenticated_user.id != user.id:
            raise ValidationError(
                {"redeem_miles": "Sign in to your customer Personal Cabinet to redeem your own loyalty miles."}
            )
        miles_discount = redeem_miles_for_booking(
            user=authenticated_user,
            booking=booking,
            miles_to_redeem=redeem_miles,
            subtotal_after_promo=booking.total_amount,
        )
        booking.miles_redeemed = redeem_miles
        booking.miles_discount_amount = miles_discount
        booking.save(update_fields=["miles_redeemed", "miles_discount_amount"])
        booking.recalculate_totals()

    return booking


def _assert_ticket_active_for_travel(ticket: Ticket, *, action_label: str) -> None:
    """Block check-in or boarding on cancelled bookings, disrupted tickets, or refunded/rebooked tickets."""
    if ticket.booking.status == BookingStatus.CANCELLED:
        raise ValidationError(
            {"booking": f"Cannot {action_label} a ticket belonging to a cancelled booking."}
        )
    if ticket.status == TicketStatus.DISRUPTED:
        raise ValidationError(
            {
                "status": (
                    f"Cannot {action_label} a disrupted ticket. Please rebook or claim a refund "
                    "in your Personal Cabinet."
                )
            }
        )
    if ticket.disruption_resolution != DisruptionResolution.NONE or ticket.refunded_amount > Decimal(
        "0.00"
    ):
        raise ValidationError(
            {"status": f"Cannot {action_label} a ticket that has already been refunded or rebooked."}
        )


@transaction.atomic
def online_check_in(*, ticket_code: str, user: User) -> Ticket:
    normalized_code = ticket_code.strip().upper()
    try:
        ticket = (
            Ticket.objects.select_for_update(of=("self",))
            .select_related("booking", "flight", "passenger", "seat_type")
            .get(ticket_code=normalized_code)
        )
    except Ticket.DoesNotExist as exc:
        raise ValidationError({"ticket_code": "Ticket not found."}) from exc

    from apps.fleet.models import AirplaneOperationalStatus

    if ticket.booking.user_id != user.id:
        raise ValidationError({"ticket_code": "You can only check in your own tickets."})
    if ticket.flight.status == FlightStatus.CANCELLED:
        raise ValidationError({"flight": "Cannot check in for a cancelled flight."})
    if ticket.flight.airplane.operational_status == AirplaneOperationalStatus.GROUNDED:
        raise ValidationError(
            {
                "flight": (
                    f"Check-in blocked: aircraft {ticket.flight.airplane.registration_number} "
                    "is currently grounded for maintenance."
                )
            }
        )
    _assert_ticket_active_for_travel(ticket, action_label="check in")
    if ticket.status != TicketStatus.PAID:
        raise ValidationError(
            {"status": f"Ticket cannot be checked in from status '{ticket.status}'."}
        )

    ticket.status = TicketStatus.CHECKED_IN
    ticket.checked_in_at = timezone.now()
    ticket.checked_in_by = user
    ticket.save(update_fields=["status", "checked_in_at", "checked_in_by"])

    publish_domain_event(
        "passenger.checked_in",
        {
            "ticket_code": ticket.ticket_code,
            "flight_number": ticket.flight.flight_number,
            "passenger": ticket.passenger.full_name,
            "seat_number": ticket.seat_number,
            "channel": "ONLINE",
        },
    )
    return ticket


@transaction.atomic
def staff_check_in(
    *,
    ticket_code: str,
    staff_user: User,
    option_ids: list | None = None,
    luggage_fee: Decimal = Decimal("0.00"),
) -> Ticket:
    from apps.fleet.models import AirplaneOperationalStatus

    normalized_code = ticket_code.strip().upper()
    booking_id = (
        Ticket.objects.filter(ticket_code=normalized_code)
        .values_list("booking_id", flat=True)
        .first()
    )
    if not booking_id:
        raise ValidationError({"ticket_code": "Ticket not found."})

    # Canonical lock hierarchy: Booking -> Ticket (both with of=("self",))
    locked_booking = Booking.objects.select_for_update(of=("self",)).get(pk=booking_id)
    try:
        ticket = (
            Ticket.objects.select_for_update(of=("self",))
            .select_related("booking", "flight__airplane", "passenger", "seat_type")
            .get(ticket_code=normalized_code)
        )
    except Ticket.DoesNotExist as exc:
        raise ValidationError({"ticket_code": "Ticket not found."}) from exc

    if ticket.flight.status == FlightStatus.CANCELLED:
        raise ValidationError({"flight": "Cannot check in for a cancelled flight."})
    if ticket.flight.airplane.operational_status == AirplaneOperationalStatus.GROUNDED:
        raise ValidationError(
            {
                "flight": (
                    f"Check-in blocked: aircraft {ticket.flight.airplane.registration_number} "
                    "is currently grounded for maintenance."
                )
            }
        )
    _assert_ticket_active_for_travel(ticket, action_label="check in")
    if ticket.status not in (TicketStatus.PAID, TicketStatus.CHECKED_IN):
        raise ValidationError(
            {"status": f"Ticket must be PAID or CHECKED_IN (current: {ticket.status})."}
        )

    luggage_fee = Decimal(luggage_fee or 0)
    if luggage_fee < 0:
        raise ValidationError({"luggage_fee": "Luggage fee cannot be negative."})

    added_options_total = Decimal("0.00")
    if option_ids:
        options = list(Option.objects.filter(id__in=option_ids, is_active=True))
        for opt in options:
            TicketOption.objects.create(
                ticket=ticket,
                option=opt,
                quantity=1,
                unit_price=opt.price,
                added_stage=AddedStage.CHECKIN,
            )
            added_options_total += opt.price

    ticket.options_total = (ticket.options_total + added_options_total).quantize(Decimal("0.01"))
    ticket.luggage_fee = (ticket.luggage_fee + luggage_fee).quantize(Decimal("0.01"))
    ticket.status = TicketStatus.CHECKED_IN
    if not ticket.checked_in_at:
        ticket.checked_in_at = timezone.now()
    ticket.checked_in_by = staff_user
    ticket.save(
        update_fields=["options_total", "luggage_fee", "status", "checked_in_at", "checked_in_by"]
    )
    # Preserve applied promo code even if the promo has expired since booking time
    locked_booking.recalculate_totals(freeze_discount=True)

    publish_domain_event(
        "passenger.checked_in",
        {
            "ticket_code": ticket.ticket_code,
            "flight_number": ticket.flight.flight_number,
            "passenger": ticket.passenger.full_name,
            "seat_number": ticket.seat_number,
            "luggage_fee": str(ticket.luggage_fee),
            "channel": "COUNTER",
            "staff": staff_user.email,
        },
    )
    return ticket


@transaction.atomic
def staff_board_passenger(*, ticket_code: str, staff_user: User) -> Ticket:
    from apps.fleet.models import AirplaneOperationalStatus

    normalized_code = ticket_code.strip().upper()
    try:
        ticket = (
            Ticket.objects.select_for_update(of=("self",))
            .select_related("booking", "flight__airplane", "passenger", "seat_type")
            .get(ticket_code=normalized_code)
        )
    except Ticket.DoesNotExist as exc:
        raise ValidationError({"ticket_code": "Ticket not found."}) from exc

    if ticket.flight.status == FlightStatus.CANCELLED:
        raise ValidationError({"flight": "Cannot board a cancelled flight."})
    _assert_ticket_active_for_travel(ticket, action_label="board")
    if ticket.flight.airplane.operational_status == AirplaneOperationalStatus.GROUNDED:
        raise ValidationError(
            {
                "flight": (
                    f"Boarding blocked: aircraft {ticket.flight.airplane.registration_number} "
                    "is currently grounded for maintenance."
                )
            }
        )
    if ticket.status == TicketStatus.BOARDED:
        raise ValidationError({"status": "Passenger is already boarded."})
    if ticket.status != TicketStatus.CHECKED_IN:
        raise ValidationError(
            {"status": f"Passenger must be checked in before boarding (current: {ticket.status})."}
        )

    ticket.status = TicketStatus.BOARDED
    ticket.boarded_at = timezone.now()
    ticket.boarded_by = staff_user
    ticket.save(update_fields=["status", "boarded_at", "boarded_by"])

    publish_domain_event(
        "passenger.boarded",
        {
            "ticket_code": ticket.ticket_code,
            "flight_number": ticket.flight.flight_number,
            "gate": ticket.flight.gate,
            "passenger": ticket.passenger.full_name,
            "seat_number": ticket.seat_number,
            "staff": staff_user.email,
        },
    )
    return ticket


@transaction.atomic
def claim_disrupted_ticket_refund(
    *, ticket_code: str, actor: User
) -> tuple[Ticket, Decimal, str]:
    """Self-service refund claim for a DISRUPTED ticket (mutually exclusive with free rebooking)."""
    from apps.copilot.models import ProposalStatus, RebookingProposal
    from apps.loyalty.services import (
        refund_redeemed_miles_for_booking,
        reverse_accrued_miles_for_booking,
    )
    from apps.notifications.tasks import send_flight_cancellation_email
    from apps.payments.services import (
        get_booking_remaining_refundable_amount,
        initiate_payment_refund,
    )

    normalized_code = ticket_code.strip().upper()
    booking_id = (
        Ticket.objects.filter(ticket_code=normalized_code)
        .values_list("booking_id", flat=True)
        .first()
    )
    if not booking_id:
        raise ValidationError({"ticket_code": "Ticket not found."})

    # Canonical lock hierarchy: Booking -> Ticket (ORDER BY id) -> Payment -> RebookingProposal
    booking = (
        Booking.objects.select_for_update(of=("self",))
        .select_related("user")
        .get(pk=booking_id)
    )
    is_supervisor = bool(actor.is_superuser or actor.role == UserRole.SUPERVISOR)
    if booking.user_id != actor.id and not is_supervisor:
        raise DomainError(
            "You do not have permission to claim a refund for this ticket.",
            status_code=int(HTTPStatus.FORBIDDEN),
        )

    non_cancelled_tickets = list(
        Ticket.objects.select_for_update(of=("self",))
        .select_related("flight", "passenger", "seat_type")
        .filter(booking=booking)
        .exclude(status=TicketStatus.CANCELLED)
        .order_by("id")
    )
    ticket = next((t for t in non_cancelled_tickets if t.ticket_code == normalized_code), None)
    if ticket is None:
        raise ValidationError(
            {"status": "This ticket has already been cancelled, refunded, or rebooked."}
        )

    if ticket.status != TicketStatus.DISRUPTED or ticket.flight.status != FlightStatus.CANCELLED:
        raise ValidationError(
            {"status": f"Ticket in status '{ticket.status}' is not eligible for a disruption refund."}
        )
    if (
        ticket.disruption_resolution != DisruptionResolution.NONE
        or ticket.refunded_amount > Decimal("0.00")
        or RebookingProposal.objects.filter(
            original_ticket=ticket, status=ProposalStatus.CONFIRMED
        ).exists()
    ):
        raise DomainError(
            "This disrupted ticket has already been resolved via rebooking or refund.",
            status_code=int(HTTPStatus.CONFLICT),
        )

    remaining_tickets = [t for t in non_cancelled_tickets if t.id != ticket.id]
    all_legs_resolved = len(remaining_tickets) == 0

    def _gross(t: Ticket) -> Decimal:
        return (t.base_fare + t.options_total + t.luggage_fee).quantize(Decimal("0.01"))

    # SEC-6: Count REBOOKED sibling legs as consumed value so they cannot be double-refunded
    rebooked_siblings = list(
        Ticket.objects.filter(
            booking=booking, disruption_resolution=DisruptionResolution.REBOOKED
        )
    )
    has_rebooked_siblings = len(rebooked_siblings) > 0
    rebooked_gross = sum((_gross(t) for t in rebooked_siblings), Decimal("0.00"))

    target_gross = _gross(ticket)
    active_gross = sum((_gross(t) for t in non_cancelled_tickets), Decimal("0.00"))
    denominator_gross = active_gross + rebooked_gross
    full_booking_refundable = all_legs_resolved and not has_rebooked_siblings
    proportion = (
        Decimal("1.00")
        if full_booking_refundable or denominator_gross <= Decimal("0.00")
        else (target_gross / denominator_gross)
    )

    remaining_cash = get_booking_remaining_refundable_amount(booking)
    if remaining_cash <= Decimal("0.00"):
        leg_refund = (
            booking.total_amount.quantize(Decimal("0.01"))
            if full_booking_refundable
            else (booking.total_amount * proportion).quantize(Decimal("0.01"))
        )
    elif full_booking_refundable:
        leg_refund = remaining_cash
    else:
        leg_refund = min(
            remaining_cash,
            (remaining_cash * proportion).quantize(Decimal("0.01")),
        )

    refund_destination = "cabinet_balance"
    if leg_refund > Decimal("0.00"):
        _refunds, refund_destination = initiate_payment_refund(
            booking=booking,
            amount=leg_refund,
            reason=f"Passenger disruption refund claim for {ticket.ticket_code}",
            idempotency_seed=f"claim-{ticket.id}",
        )

    ticket.status = TicketStatus.CANCELLED
    ticket.disruption_resolution = DisruptionResolution.REFUNDED
    ticket.refunded_amount = leg_refund
    ticket.save(update_fields=["status", "disruption_resolution", "refunded_amount"])

    # Invalidate any pending Copilot rebooking proposals for this ticket
    RebookingProposal.objects.filter(
        original_ticket=ticket,
        status=ProposalStatus.PENDING_CONFIRMATION,
    ).update(status=ProposalStatus.REJECTED)

    reverse_accrued_miles_for_booking(booking, proportion=proportion)
    if all_legs_resolved:
        if booking.miles_redeemed > 0 and not has_rebooked_siblings:
            refund_redeemed_miles_for_booking(booking)
        booking.status = BookingStatus.CANCELLED
        booking.save(update_fields=["status"])
    else:
        remaining_subtotal = sum(
            (_gross(t) for t in remaining_tickets), Decimal("0.00")
        ).quantize(Decimal("0.01"))
        booking.status = BookingStatus.PARTIALLY_CANCELLED
        booking.subtotal_amount = remaining_subtotal
        booking.total_amount = max(
            booking.total_amount - leg_refund, Decimal("0.00")
        ).quantize(Decimal("0.01"))
        booking.save(update_fields=["status", "subtotal_amount", "total_amount"])

    transaction.on_commit(
        partial(
            send_flight_cancellation_email.delay,
            recipient=booking.contact_email,
            flight_number=ticket.flight.flight_number,
            booking_reference=booking.booking_reference,
            refund_amount=str(leg_refund),
            refund_destination=refund_destination,
            resolution_mode="REFUND",
        )
    )
    publish_domain_event(
        "ticket.disruption_refund_claimed",
        {
            "ticket_code": ticket.ticket_code,
            "booking_reference": booking.booking_reference,
            "flight_number": ticket.flight.flight_number,
            "refund_amount": str(leg_refund),
            "refund_destination": refund_destination,
        },
    )
    return ticket, leg_refund, refund_destination
