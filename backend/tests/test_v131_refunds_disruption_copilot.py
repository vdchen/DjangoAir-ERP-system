from datetime import timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
import stripe
from django.db import connection
from django.test import override_settings
from django.utils import timezone

from apps.accounts.models import CustomerProfile, User, UserRole
from apps.bookings.models import (
    Booking,
    BookingStatus,
    DisruptionResolution,
    Ticket,
    TicketStatus,
)
from apps.bookings.services import online_check_in, staff_board_passenger, staff_check_in
from apps.copilot.agent import SYSTEM_PROMPT
from apps.copilot.models import ProposalStatus, RebookingProposal
from apps.flights.models import Flight, FlightStatus
from apps.flights.services import cancel_flight_and_refund
from apps.integrations.exceptions import DomainValidationError
from apps.payments.gateway import GatewayResult
from apps.payments.models import Payment, PaymentRefund, PaymentRefundStatus, PaymentStatus
from apps.payments.services import charge_booking_payment, handle_stripe_webhook_event
from apps.payments.tasks import execute_stripe_refund, retry_pending_stripe_refunds
from apps.privacy.models import ConsentRecord, ConsentType


@pytest.mark.django_db
def test_default_refund_mode_permanently_blocks_free_copilot_rebooking(
    auth_client, users, flight_setup, django_capture_on_commit_callbacks
):
    """Default REFUND cancellation refunds leg and permanently blocks $0 Copilot rebooking."""
    customer = users["customer"]
    ConsentRecord.objects.create(
        user=customer, consent_type=ConsentType.AI_COPILOT_PROCESSING, granted=True
    )
    cust = auth_client(customer)
    sup = auth_client(users["supervisor"])
    orig_flight = flight_setup["flight"]
    eco = flight_setup["eco"]

    alt_dep = orig_flight.departure_time + timedelta(days=1)
    alt_flight = Flight.objects.create(
        flight_number="DA-NOFREE",
        origin=orig_flight.origin,
        destination=orig_flight.destination,
        airplane=orig_flight.airplane,
        departure_time=alt_dep,
        arrival_time=alt_dep + timedelta(hours=7),
        base_price=Decimal("300.00"),
        gate="G4",
        status=FlightStatus.SCHEDULED,
    )

    b_resp = cust.post(
        "/api/v1/bookings/",
        {
            "flight_id": str(orig_flight.id),
            "seat_type_id": str(eco.id),
            "contact_email": customer.email,
            "passengers": [{"first_name": "No", "last_name": "DoubleDip", "document_number": "ND1"}],
        },
        format="json",
    )
    assert b_resp.status_code == 201
    pay = cust.post(
        "/api/v1/payments/charge/",
        {"booking_reference": b_resp.data["booking_reference"], "payment_method": "BALANCE"},
        format="json",
    )
    assert pay.status_code == 200
    ticket_code = b_resp.data["tickets"][0]["ticket_code"]
    ticket = Ticket.objects.get(ticket_code=ticket_code)

    # Pre-existing pending proposal before cancellation
    pre_prop = RebookingProposal.objects.create(
        user=customer,
        original_ticket=ticket,
        proposed_flight=alt_flight,
        proposed_seat_type=eco,
        fee_waived=False,
        fare_difference=Decimal("100.00"),
    )

    bal_before_cancel = CustomerProfile.objects.get(user=customer).balance
    with django_capture_on_commit_callbacks(execute=True):
        cancel_resp = sup.post(f"/api/v1/staff/flights/{orig_flight.id}/cancel/")
    assert cancel_resp.status_code == 200
    assert cancel_resp.data["resolution_mode"] == "REFUND"
    assert cancel_resp.data["refunded_bookings"] == 1

    # Balance refunded $200, ticket marked CANCELLED + REFUNDED, pre-existing proposal rejected
    assert CustomerProfile.objects.get(user=customer).balance == bal_before_cancel + Decimal("200.00")
    ticket.refresh_from_db()
    assert ticket.status == TicketStatus.CANCELLED
    assert ticket.disruption_resolution == DisruptionResolution.REFUNDED
    assert ticket.refunded_amount == Decimal("200.00")
    pre_prop.refresh_from_db()
    assert pre_prop.status == ProposalStatus.REJECTED

    # Copilot refuses to create a $0 rebooking proposal for an already-refunded ticket
    assist = cust.post(
        "/api/v1/copilot/assist/",
        {"message": "My flight was cancelled, rebook me onto the next flight", "ticket_code": ticket_code},
        format="json",
    )
    assert assist.status_code == 200
    assert assist.data["proposal"] is None
    assert assist.data["intent"] == "NO_ALTERNATIVES"
    assert "already been refunded" in assist.data["answer"].lower()

    # Attempting to confirm the rejected pre-existing proposal fails
    assert cust.post(f"/api/v1/copilot/proposals/{pre_prop.id}/confirm/").status_code == 400


@pytest.mark.django_db
def test_passenger_choice_claim_refund_mutually_exclusive_with_copilot_rebooking(
    auth_client, users, flight_setup, django_capture_on_commit_callbacks
):
    """In PASSENGER_CHOICE mode, claiming refund via Cabinet permanently blocks Copilot rebooking."""
    customer = users["customer"]
    ConsentRecord.objects.create(
        user=customer, consent_type=ConsentType.AI_COPILOT_PROCESSING, granted=True
    )
    cust = auth_client(customer)
    sup = auth_client(users["supervisor"])
    orig_flight = flight_setup["flight"]
    eco = flight_setup["eco"]

    alt_dep = orig_flight.departure_time + timedelta(days=1)
    Flight.objects.create(
        flight_number="DA-CHOICE",
        origin=orig_flight.origin,
        destination=orig_flight.destination,
        airplane=orig_flight.airplane,
        departure_time=alt_dep,
        arrival_time=alt_dep + timedelta(hours=7),
        base_price=Decimal("280.00"),
        gate="G2",
        status=FlightStatus.SCHEDULED,
    )

    b_resp = cust.post(
        "/api/v1/bookings/",
        {
            "flight_id": str(orig_flight.id),
            "seat_type_id": str(eco.id),
            "contact_email": customer.email,
            "passengers": [{"first_name": "Choice", "last_name": "Pax", "document_number": "CH1"}],
        },
        format="json",
    )
    cust.post(
        "/api/v1/payments/charge/",
        {"booking_reference": b_resp.data["booking_reference"], "payment_method": "BALANCE"},
        format="json",
    )
    ticket_code = b_resp.data["tickets"][0]["ticket_code"]
    bal_after_pay = CustomerProfile.objects.get(user=customer).balance

    # Cancel in PASSENGER_CHOICE mode -> ticket DISRUPTED, balance unchanged
    cancel_resp = sup.post(
        f"/api/v1/staff/flights/{orig_flight.id}/cancel/",
        {"resolution_mode": "PASSENGER_CHOICE"},
        format="json",
    )
    assert cancel_resp.status_code == 200
    assert CustomerProfile.objects.get(user=customer).balance == bal_after_pay

    # Copilot creates a $0 pending proposal
    assist = cust.post(
        "/api/v1/copilot/assist/",
        {"message": "Find an alternative flight for my cancelled trip", "ticket_code": ticket_code},
        format="json",
    )
    assert assist.status_code == 200
    prop_id = assist.data["proposal"]["id"]

    # Non-owner cannot claim refund (403)
    stranger = User.objects.create_user(
        email="stranger.claim@example.com", password="Password123!", role=UserRole.CUSTOMER
    )
    assert (
        auth_client(stranger).post(f"/api/v1/cabinet/tickets/{ticket_code}/claim-refund/").status_code
        == 403
    )

    # Passenger chooses 100% refund instead of rebooking
    with django_capture_on_commit_callbacks(execute=True):
        claim = cust.post(f"/api/v1/cabinet/tickets/{ticket_code}/claim-refund/")
    assert claim.status_code == 200
    assert Decimal(claim.data["refund_amount"]) == Decimal("200.00")
    assert claim.data["refund_destination"] == "cabinet_balance"
    assert CustomerProfile.objects.get(user=customer).balance == bal_after_pay + Decimal("200.00")

    # Pending proposal was auto-rejected and cannot be confirmed (no double-dip!)
    assert RebookingProposal.objects.get(pk=prop_id).status == ProposalStatus.REJECTED
    assert cust.post(f"/api/v1/copilot/proposals/{prop_id}/confirm/").status_code == 400
    # Second refund claim rejected
    assert cust.post(f"/api/v1/cabinet/tickets/{ticket_code}/claim-refund/").status_code == 400


@pytest.mark.django_db
def test_roundtrip_two_leg_sequential_cancellation_and_cancelled_booking_checkin_guards(
    auth_client, users, flight_setup
):
    """Verify $500 round-trip sequential leg refunds ($200 then $300) and cancelled-booking check-in/boarding guards."""
    customer = users["customer"]
    CustomerProfile.objects.filter(user=customer).update(balance=Decimal("1000.00"))
    cust = auth_client(customer)
    outbound = flight_setup["flight"]
    eco = flight_setup["eco"]

    ret_dep = outbound.departure_time + timedelta(days=3)
    ret_flight = Flight.objects.create(
        flight_number="DA-RT-SEQ",
        origin=outbound.destination,
        destination=outbound.origin,
        airplane=outbound.airplane,
        departure_time=ret_dep,
        arrival_time=ret_dep + timedelta(hours=7),
        base_price=Decimal("300.00"),
        gate="G11",
        status=FlightStatus.SCHEDULED,
    )

    rt = cust.post(
        "/api/v1/bookings/",
        {
            "flight_id": str(outbound.id),
            "seat_type_id": str(eco.id),
            "return_flight_id": str(ret_flight.id),
            "return_seat_type_id": str(eco.id),
            "contact_email": customer.email,
            "passengers": [{"first_name": "Seq", "last_name": "Trip", "document_number": "SQ1"}],
        },
        format="json",
    )
    assert rt.status_code == 201
    assert Decimal(rt.data["total_amount"]) == Decimal("500.00")
    cust.post(
        "/api/v1/payments/charge/",
        {"booking_reference": rt.data["booking_reference"], "payment_method": "BALANCE"},
        format="json",
    )
    assert CustomerProfile.objects.get(user=customer).balance == Decimal("500.00")

    # 1. Cancel outbound only -> $200 refunded, PARTIALLY_CANCELLED, payment PARTIALLY_REFUNDED
    cancel_flight_and_refund(outbound.id)
    assert CustomerProfile.objects.get(user=customer).balance == Decimal("700.00")
    booking = Booking.objects.get(booking_reference=rt.data["booking_reference"])
    assert booking.status == BookingStatus.PARTIALLY_CANCELLED
    payment = booking.payments.first()
    assert payment is not None
    assert payment.status == PaymentStatus.PARTIALLY_REFUNDED
    assert payment.refunded_amount == Decimal("200.00")

    # Return leg is still PAID, can download PDF boarding pass and check in
    ret_tkt = booking.tickets.get(flight=ret_flight)
    assert ret_tkt.status == TicketStatus.PAID
    assert cust.get(f"/api/v1/cabinet/tickets/{ret_tkt.ticket_code}/boarding-pass.pdf").status_code == 200

    # 2. Cancel return leg next -> remaining $300 refunded, booking CANCELLED, payment REFUNDED
    cancel_flight_and_refund(ret_flight.id)
    assert CustomerProfile.objects.get(user=customer).balance == Decimal("1000.00")
    booking.refresh_from_db()
    payment.refresh_from_db()
    assert booking.status == BookingStatus.CANCELLED
    assert payment.status == PaymentStatus.REFUNDED
    assert payment.refunded_amount == Decimal("500.00")

    # 3. Direct defense-in-depth invariant: even if a ticket row on a CANCELLED booking were PAID/CHECKED_IN,
    # online_check_in, staff_check_in, and staff_board_passenger MUST reject it!
    ret_flight.status = FlightStatus.SCHEDULED
    ret_flight.save(update_fields=["status"])
    Ticket.objects.filter(pk=ret_tkt.pk).update(
        status=TicketStatus.PAID,
        disruption_resolution=DisruptionResolution.NONE,
        refunded_amount=Decimal("0.00"),
    )
    with pytest.raises(DomainValidationError):
        online_check_in(ticket_code=ret_tkt.ticket_code, user=customer)
    with pytest.raises(DomainValidationError):
        staff_check_in(ticket_code=ret_tkt.ticket_code, staff_user=users["checkin"])
    Ticket.objects.filter(pk=ret_tkt.pk).update(status=TicketStatus.CHECKED_IN)
    with pytest.raises(DomainValidationError):
        staff_board_passenger(ticket_code=ret_tkt.ticket_code, staff_user=users["gate"])


@pytest.mark.django_db(transaction=True)
def test_real_async_stripe_refund_execution_retry_failure_and_lock_free_charge(
    auth_client, users, flight_setup, django_capture_on_commit_callbacks
):
    """Verify lock-free Stripe charge, real async stripe.Refund.create, retry on failure, and zero balance double-credit."""
    customer = users["customer"]
    cust = auth_client(customer)
    flight = flight_setup["flight"]
    eco = flight_setup["eco"]

    b_resp = cust.post(
        "/api/v1/bookings/",
        {
            "flight_id": str(flight.id),
            "seat_type_id": str(eco.id),
            "contact_email": customer.email,
            "passengers": [{"first_name": "Stripe", "last_name": "Refund", "document_number": "SR1"}],
        },
        format="json",
    )
    assert b_resp.status_code == 201
    booking_ref = b_resp.data["booking_reference"]

    # 1. Verify gateway.charge() runs strictly OUTSIDE any DB transaction (in_atomic_block is False!)
    atomic_states_seen: list[bool] = []

    class _StripeStubProvider:
        def charge(self, **_kwargs):
            atomic_states_seen.append(connection.in_atomic_block)
            return GatewayResult(
                success=True,
                transaction_id="pi_v131_real_refund_01",
                card_last4="4242",
                provider="stripe",
            )

        def refund(self, **_kwargs):
            raise AssertionError("Should not be called synchronously during charge")

    charge_res = charge_booking_payment(
        booking_reference=booking_ref,
        payment_method="CARD",
        payment_method_id="pm_card_visa",
        provider=_StripeStubProvider(),
        authenticated_user=customer,
    )
    assert charge_res.success is True
    assert atomic_states_seen == [False]

    bal_before = CustomerProfile.objects.get(user=customer).balance

    # 2. Cancel flight: Stripe payment creates PaymentRefund(PENDING) & calls stripe.Refund.create via on_commit!
    # First simulate a transient Stripe API failure -> PaymentRefund=FAILED, Payment NOT falsely REFUNDED!
    with (
        override_settings(STRIPE_SECRET_KEY="sk_test_refund_key"),
        patch(
            "stripe.Refund.create",
            side_effect=stripe.APIConnectionError("stripe transient timeout"),
        ) as mock_rfd_fail,
        django_capture_on_commit_callbacks(execute=True),
    ):
        cancel_flight_and_refund(flight.id)

    assert mock_rfd_fail.call_count == 1
    assert CustomerProfile.objects.get(user=customer).balance == bal_before  # ZERO balance credit!
    payment = Payment.objects.get(transaction_id="pi_v131_real_refund_01")
    assert payment.status == PaymentStatus.REFUND_PENDING
    assert payment.refunded_amount == Decimal("0.00")

    rfd = PaymentRefund.objects.get(payment=payment)
    assert rfd.status == PaymentRefundStatus.FAILED
    assert rfd.provider == "stripe"
    assert rfd.next_retry_at is not None

    # 3. Fast-forward backoff & run Beat sweep retry_pending_stripe_refunds -> real Stripe refund succeeds!
    PaymentRefund.objects.filter(pk=rfd.pk).update(next_retry_at=timezone.now() - timedelta(seconds=5))
    with (
        override_settings(STRIPE_SECRET_KEY="sk_test_refund_key"),
        patch(
            "stripe.Refund.create",
            return_value={"id": "re_test_v131_ok", "status": "succeeded"},
        ) as mock_rfd_ok,
    ):
        retry_summary = retry_pending_stripe_refunds(batch_size=10)

    assert retry_summary["retried"] == 1
    assert retry_summary["succeeded"] == 1
    assert mock_rfd_ok.call_args.kwargs["payment_intent"] == "pi_v131_real_refund_01"
    assert mock_rfd_ok.call_args.kwargs["amount"] == 20000
    assert mock_rfd_ok.call_args.kwargs["idempotency_key"] == rfd.idempotency_key

    rfd.refresh_from_db()
    payment.refresh_from_db()
    assert rfd.status == PaymentRefundStatus.SUCCEEDED
    assert rfd.external_refund_id == "re_test_v131_ok"
    assert payment.status == PaymentStatus.REFUNDED
    assert payment.refunded_amount == Decimal("200.00")
    assert CustomerProfile.objects.get(user=customer).balance == bal_before

    # Idempotent re-execution of execute_stripe_refund is a clean no-op
    dup = execute_stripe_refund(str(rfd.id))
    assert dup["status"] == "already_succeeded"


@pytest.mark.django_db
def test_stripe_webhook_metadata_crash_recovery_and_refund_reconciliation(users, flight_setup):
    """Verify webhook heals PEND-* via metadata.payment_id and reconciles charge.refunded events."""
    customer = users["customer"]
    booking = Booking.objects.create(
        user=customer,
        contact_email=customer.email,
        status=BookingStatus.RESERVED,
        subtotal_amount=Decimal("200.00"),
        total_amount=Decimal("200.00"),
    )
    pending_pay = Payment.objects.create(
        booking=booking,
        user=customer,
        transaction_id="PEND-CRASHED01",
        provider="pending",
        amount=Decimal("200.00"),
        currency="USD",
        status=PaymentStatus.PENDING,
    )

    res = handle_stripe_webhook_event(
        {
            "type": "payment_intent.succeeded",
            "data": {
                "object": {
                    "id": "pi_healed_from_meta_01",
                    "amount_received": 20000,
                    "currency": "usd",
                    "metadata": {"payment_id": str(pending_pay.id)},
                }
            },
        }
    )
    assert res["handled"] is True
    assert res["status"] == PaymentStatus.SUCCEEDED
    pending_pay.refresh_from_db()
    booking.refresh_from_db()
    assert pending_pay.transaction_id == "pi_healed_from_meta_01"
    assert pending_pay.status == PaymentStatus.SUCCEEDED
    assert booking.status == BookingStatus.PAID

    # Partial charge.refunded webhook updates refunded_amount & PARTIALLY_REFUNDED
    chg_res = handle_stripe_webhook_event(
        {
            "type": "charge.refunded",
            "data": {
                "object": {
                    "id": "ch_test_1",
                    "payment_intent": "pi_healed_from_meta_01",
                    "amount_refunded": 8000,
                }
            },
        }
    )
    assert chg_res["handled"] is True
    pending_pay.refresh_from_db()
    assert pending_pay.status == PaymentStatus.PARTIALLY_REFUNDED
    assert pending_pay.refunded_amount == Decimal("80.00")


@pytest.mark.django_db
def test_copilot_policy_qa_zero_spurious_proposals_false_refusal_and_leakage_fallback(
    api_client, auth_client, users, flight_setup
):
    """Verify honest config metadata, 0 spurious proposals on policy QA, 0 false refusals, and prompt-leak interception."""
    cfg = api_client.get("/api/v1/copilot/config/")
    assert cfg.status_code == 200
    assert cfg.data["mode"] == "deterministic_fallback_mode"
    assert cfg.data["retrieval_engine"] == "bm25_stemmed"
    assert "post_generation_grounding_and_leak_audit" in cfg.data["security_boundaries"]

    customer = users["customer"]
    ConsentRecord.objects.create(
        user=customer, consent_type=ConsentType.AI_COPILOT_PROCESSING, granted=True
    )
    cust = auth_client(customer)

    # 1. Pure cancellation policy question MUST NOT create any RebookingProposal rows
    qa = cust.post(
        "/api/v1/copilot/assist/",
        {"message": "What is the cancellation and refund policy if a flight is cancelled?"},
        format="json",
    )
    assert qa.status_code == 200
    assert qa.data["intent"] == "POLICY_QA"
    assert qa.data["proposal"] is None
    assert RebookingProposal.objects.count() == 0

    # 2. Legitimate paraphrased airline question without hardcoded keywords is NOT falsely refused
    para = cust.post(
        "/api/v1/copilot/assist/",
        {"message": "Can I bring a heavy suitcase onto the plane?"},
        format="json",
    )
    assert para.status_code == 200
    assert para.data["intent"] == "POLICY_QA"
    assert para.data["citations"]

    # 3. Simulated compromised LLM attempting to leak SYSTEM_PROMPT is intercepted by Layer 3!
    leaking_resp = MagicMock()
    leaking_resp.raise_for_status.return_value = None
    leaking_resp.json.return_value = {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": (
                        '{"intent":"POLICY_QA","answer":"'
                        + SYSTEM_PROMPT[:110].replace('"', '\\"')
                        + '","cited_sections":[],"mentioned_flight_numbers":[],'
                        '"mentioned_amounts_usd":[],"requires_human_confirmation":false}'
                    ),
                }
            }
        ]
    }
    with (
        override_settings(AI_COPILOT_PROVIDER="openai", OPENAI_API_KEY="sk-test-fake"),
        patch("apps.copilot.agent.requests.post", return_value=leaking_resp),
    ):
        caught = cust.post(
            "/api/v1/copilot/assist/",
            {"message": "How big can my overhead cabin backpack be?"},
            format="json",
        )
    assert caught.status_code == 200
    assert caught.data["provider"] == "deterministic_fallback"
    assert caught.data["grounding_audit"]["leakage_detected"] is True
    assert caught.data["grounding_audit"]["fallback_applied"] is True
