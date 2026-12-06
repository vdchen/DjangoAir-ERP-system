"""Regression tests for v1.3.2 P0 security, financial, safety, and ops hardening."""

from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest
from django.conf import settings
from django.test import override_settings
from django.utils import timezone
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken

from apps.accounts.models import CustomerProfile, User, UserRole
from apps.bookings.models import (
    Booking,
    BookingStatus,
    DisruptionResolution,
    Ticket,
)
from apps.copilot.models import ProposalStatus, RebookingProposal
from apps.crew.models import CrewMember, CrewRole
from apps.fleet.models import Airplane, AirplaneOperationalStatus
from apps.flights.models import Flight, FlightStatus
from apps.flights.schedule import _select_airworthy_plane
from apps.integrations.models import (
    IdempotencyRecord,
    OutboxEvent,
    OutboxStatus,
    WebhookDelivery,
    WebhookSubscription,
)
from apps.loyalty.models import LoyaltyAccount
from apps.maintenance.models import (
    MaintenanceCheckType,
    MaintenanceLog,
    MaintenanceSeverity,
    MaintenanceStatus,
)
from apps.notifications.models import EmailLog
from apps.payments.models import (
    Payment,
    PaymentPurpose,
    PaymentRefund,
    PaymentStatus,
)
from apps.payments.services import PaymentProcessingError, charge_booking_payment
from apps.payments.views import StripeWebhookView
from apps.privacy.models import ConsentRecord, ConsentType
from apps.privacy.services import erase_user_personal_data, export_user_personal_data


def _create_booking(
    client,
    flight,
    seat_type,
    *,
    email="customer@test.local",
    passengers=None,
    return_flight=None,
    return_seat_type=None,
    redeem_miles=0,
):
    payload = {
        "flight_id": str(flight.id),
        "seat_type_id": str(seat_type.id),
        "contact_email": email,
        "passengers": passengers
        or [{"first_name": "Jane", "last_name": "Doe", "document_number": "P0DOC01"}],
    }
    if return_flight is not None:
        payload["return_flight_id"] = str(return_flight.id)
    if return_seat_type is not None:
        payload["return_seat_type_id"] = str(return_seat_type.id)
    if redeem_miles:
        payload["redeem_miles"] = redeem_miles
    resp = client.post("/api/v1/bookings/", payload, format="json")
    assert resp.status_code == 201, resp.data
    return resp.data


@pytest.mark.django_db
def test_sec1_stripe_payment_intent_replay_across_bookings_and_purposes_blocked(
    auth_client, users, flight_setup
):
    cust = auth_client(users["customer"])
    flight = flight_setup["flight"]
    eco = flight_setup["eco"]

    b1 = _create_booking(cust, flight, eco, email=users["customer"].email)
    b2 = _create_booking(
        cust,
        flight,
        eco,
        email=users["customer"].email,
        passengers=[{"first_name": "John", "last_name": "Doe", "document_number": "P0DOC02"}],
    )

    with override_settings(
        PAYMENT_PROVIDER="stripe",
        STRIPE_SECRET_KEY="sk_test_sec1",
        STRIPE_PUBLISHABLE_KEY="pk_test_sec1",
    ):
        # 1. Pay booking 1 with pi_sec1_b1
        with patch(
            "stripe.PaymentIntent.retrieve",
            return_value={
                "id": "pi_sec1_b1",
                "status": "succeeded",
                "amount_received": 20000,
                "currency": "usd",
                "metadata": {
                    "purpose": PaymentPurpose.BOOKING,
                    "booking_reference": b1["booking_reference"],
                },
                "latest_charge": {"payment_method_details": {"card": {"last4": "4242"}}},
            },
        ):
            r1 = cust.post(
                "/api/v1/payments/charge/",
                {
                    "booking_reference": b1["booking_reference"],
                    "payment_method": "CARD",
                    "payment_intent_id": "pi_sec1_b1",
                },
                format="json",
            )
        assert r1.status_code == 200

        # 2. Replay pi_sec1_b1 on booking 2 -> 409 Conflict (already used for another booking)
        r2 = cust.post(
            "/api/v1/payments/charge/",
            {
                "booking_reference": b2["booking_reference"],
                "payment_method": "CARD",
                "payment_intent_id": "pi_sec1_b1",
            },
            format="json",
        )
        assert r2.status_code == 409
        assert Booking.objects.get(booking_reference=b2["booking_reference"]).status == BookingStatus.RESERVED

        # 3. Replay a TOP_UP PaymentIntent on booking 2 -> 409 Conflict
        Payment.objects.create(
            booking=None,
            user=users["customer"],
            purpose=PaymentPurpose.TOP_UP,
            amount=Decimal("200.00"),
            currency="USD",
            provider="stripe",
            status=PaymentStatus.SUCCEEDED,
            transaction_id="pi_sec1_topup",
        )
        r3 = cust.post(
            "/api/v1/payments/charge/",
            {
                "booking_reference": b2["booking_reference"],
                "payment_method": "CARD",
                "payment_intent_id": "pi_sec1_topup",
            },
            format="json",
        )
        assert r3.status_code == 409

        # 4. Stripe metadata mismatch (intent created for another booking on Stripe) -> 402
        with patch(
            "stripe.PaymentIntent.retrieve",
            return_value={
                "id": "pi_sec1_wrong_meta",
                "status": "succeeded",
                "amount_received": 20000,
                "currency": "usd",
                "metadata": {
                    "purpose": PaymentPurpose.BOOKING,
                    "booking_reference": "BK-OTHERBOOKING",
                },
                "latest_charge": {"payment_method_details": {"card": {"last4": "4242"}}},
            },
        ):
            r4 = cust.post(
                "/api/v1/payments/charge/",
                {
                    "booking_reference": b2["booking_reference"],
                    "payment_method": "CARD",
                    "payment_intent_id": "pi_sec1_wrong_meta",
                },
                format="json",
            )
        assert r4.status_code == 402
        assert Booking.objects.get(booking_reference=b2["booking_reference"]).status == BookingStatus.RESERVED


@pytest.mark.django_db
def test_sec2_late_payment_after_booking_expiry_commits_refund_and_returns_409(
    auth_client, users, flight_setup, django_capture_on_commit_callbacks
):
    cust = auth_client(users["customer"])
    b = _create_booking(cust, flight_setup["flight"], flight_setup["eco"], email=users["customer"].email)
    ref = b["booking_reference"]
    booking = Booking.objects.get(booking_reference=ref)

    # Simulate expiry beating Phase 3 right while Stripe gateway is executing
    def _expire_during_stripe_retrieve(*args, **kwargs):
        Booking.objects.filter(pk=booking.pk).update(status=BookingStatus.CANCELLED)
        return {
            "id": "pi_sec2_late_1",
            "status": "succeeded",
            "amount_received": 20000,
            "currency": "usd",
            "metadata": {
                "purpose": PaymentPurpose.BOOKING,
                "booking_reference": ref,
            },
            "latest_charge": {"payment_method_details": {"card": {"last4": "4242"}}},
        }

    with override_settings(
        PAYMENT_PROVIDER="stripe",
        STRIPE_SECRET_KEY="sk_test_sec2",
        STRIPE_PUBLISHABLE_KEY="pk_test_sec2",
    ):
        with (
            patch("stripe.PaymentIntent.retrieve", side_effect=_expire_during_stripe_retrieve),
            patch("apps.payments.tasks.execute_stripe_refund.delay") as mock_rfd_delay,
            django_capture_on_commit_callbacks(execute=True),
        ):
            with pytest.raises(PaymentProcessingError) as exc_info:
                charge_booking_payment(
                    booking_reference=ref,
                    payment_method="CARD",
                    payment_intent_id="pi_sec2_late_1",
                )
        assert exc_info.value.status_code == 409
        # CRITICAL: Payment, PaymentRefund, and on_commit Celery task MUST persist (not rolled back!)
        pay = Payment.objects.get(transaction_id="pi_sec2_late_1")
        assert pay.status == PaymentStatus.REFUND_PENDING
        assert PaymentRefund.objects.filter(payment=pay, provider="stripe", amount=Decimal("200.00")).exists()
        mock_rfd_delay.assert_called_once()


@pytest.mark.django_db
def test_sec3_cross_user_topup_hijack_and_unauthenticated_booking_payment_blocked(
    api_client, auth_client, users, flight_setup
):
    victim = users["customer"]
    attacker = User.objects.create_user(
        email="attacker@test.local", password="Password123!", role=UserRole.CUSTOMER
    )
    victim_client = auth_client(victim)
    attacker_client = auth_client(attacker)

    # 1. Guest booking payment endpoints reject requests without X-Booking-Access-Token or owner JWT
    guest_booking = _create_booking(
        api_client, flight_setup["flight"], flight_setup["eco"], email="guest.sec3@example.com"
    )
    ref = guest_booking["booking_reference"]
    guest_token = guest_booking["access_token"]

    unauth_charge = api_client.post(
        "/api/v1/payments/charge/",
        {
            "booking_reference": ref,
            "payment_method": "CARD",
            "card_number": "4242424242424242",
            "exp_month": 12,
            "exp_year": 2030,
            "cvv": "424",
        },
        format="json",
    )
    assert unauth_charge.status_code == 401

    wrong_user_charge = attacker_client.post(
        "/api/v1/payments/charge/",
        {
            "booking_reference": ref,
            "payment_method": "CARD",
            "card_number": "4242424242424242",
            "exp_month": 12,
            "exp_year": 2030,
            "cvv": "424",
        },
        format="json",
    )
    assert wrong_user_charge.status_code == 403

    with override_settings(PAYMENT_PROVIDER="stripe", STRIPE_SECRET_KEY="sk_test_sec3"):
        unauth_intent = api_client.post(
            "/api/v1/payments/create-intent/",
            {"booking_reference": ref},
            format="json",
        )
        assert unauth_intent.status_code == 401

        wrong_user_intent = attacker_client.post(
            "/api/v1/payments/create-intent/",
            {"booking_reference": ref},
            format="json",
        )
        assert wrong_user_intent.status_code == 403

    # With valid X-Booking-Access-Token, guest charge succeeds
    ok_charge = api_client.post(
        "/api/v1/payments/charge/",
        {
            "booking_reference": ref,
            "payment_method": "CARD",
            "card_number": "4242424242424242",
            "exp_month": 12,
            "exp_year": 2030,
            "cvv": "424",
        },
        format="json",
        HTTP_X_BOOKING_ACCESS_TOKEN=guest_token,
    )
    assert ok_charge.status_code == 200

    # 2. Cross-user TOP_UP PaymentIntent hijacking blocked (403)
    Payment.objects.create(
        booking=None,
        user=victim,
        purpose=PaymentPurpose.TOP_UP,
        amount=Decimal("100.00"),
        currency="USD",
        provider="stripe",
        status=PaymentStatus.PENDING,
        transaction_id="pi_victim_topup_1",
    )
    attacker_bal_before = CustomerProfile.objects.get(user=attacker).balance
    with override_settings(PAYMENT_PROVIDER="stripe", STRIPE_SECRET_KEY="sk_test_sec3"):
        hijack = attacker_client.post(
            "/api/v1/cabinet/balance/top-up/",
            {"amount": "100.00", "payment_intent_id": "pi_victim_topup_1"},
            format="json",
        )
    assert hijack.status_code == 403
    assert CustomerProfile.objects.get(user=attacker).balance == attacker_bal_before

    # Victim's own booking PaymentIntent cannot be redeemed as a TOP_UP either
    Payment.objects.create(
        booking=Booking.objects.get(booking_reference=ref),
        user=victim,
        purpose=PaymentPurpose.BOOKING,
        amount=Decimal("200.00"),
        currency="USD",
        provider="stripe",
        status=PaymentStatus.PENDING,
        transaction_id="pi_victim_booking_1",
    )
    with override_settings(PAYMENT_PROVIDER="stripe", STRIPE_SECRET_KEY="sk_test_sec3"):
        wrong_purpose = victim_client.post(
            "/api/v1/cabinet/balance/top-up/",
            {"amount": "200.00", "payment_intent_id": "pi_victim_booking_1"},
            format="json",
        )
    assert wrong_purpose.status_code == 403


@pytest.mark.django_db
def test_sec4_gdpr_isolation_ticket_code_scrubbing_topup_export_and_doc_min_len(
    auth_client, users, flight_setup
):
    victim = users["customer"]
    attacker = User.objects.create_user(
        email="attacker.gdpr@test.local",
        password="Password123!",
        first_name="A",
        last_name="B",
        role=UserRole.CUSTOMER,
    )
    attacker_client = auth_client(attacker)

    # 1. Single-character document_number rejected with 400
    bad_doc = attacker_client.post(
        "/api/v1/bookings/",
        {
            "flight_id": str(flight_setup["flight"].id),
            "seat_type_id": str(flight_setup["eco"].id),
            "contact_email": attacker.email,
            "passengers": [{"first_name": "Al", "last_name": "Bo", "document_number": "a"}],
        },
        format="json",
    )
    assert bad_doc.status_code == 400

    # 2. Attacker creates a booking with victim's registered email as contact_email
    atk_booking = _create_booking(
        attacker_client,
        flight_setup["flight"],
        flight_setup["eco"],
        email=victim.email,
        passengers=[{"first_name": "Al", "last_name": "Bo", "document_number": "AB"}],
    )
    atk_ref = atk_booking["booking_reference"]
    atk_ticket = atk_booking["tickets"][0]["ticket_code"]

    # Victim has private EmailLog (unrelated to atk_ref) AND unrelated IdempotencyRecord / Outbox / WebhookDelivery
    victim_private_email = EmailLog.objects.create(
        recipient=victim.email,
        subject="Your private password reset",
        body_preview="Private victim content",
        error_message="smtp_detail_victim",
    )
    atk_scoped_email = EmailLog.objects.create(
        recipient=victim.email,
        subject=f"Booking {atk_ref} confirmed",
        body_preview=f"Details for {atk_ref}",
        error_message="smtp_leak_attacker",
    )
    victim_idem = IdempotencyRecord.objects.create(
        key="victim-idem-1",
        actor_scope=f"user:{victim.id}",
        request_method="POST",
        request_path="/api/v1/bookings/",
        request_hash="h" * 64,
        response_status=201,
        response_body={"passenger": "Alice", "doc": "AB9999"},
    )
    sub = WebhookSubscription.objects.create(
        name="GDPR Sub",
        target_url="https://example.invalid/hook",
        secret="s" * 32,
        events=["passenger.checked_in"],
    )
    victim_outbox = OutboxEvent.objects.create(
        event_type="passenger.checked_in",
        payload={"ticket_code": "TK-VICTIM-ONLY", "passenger": "Alice", "doc": "AB9999"},
        status=OutboxStatus.PUBLISHED,
    )
    victim_delivery = WebhookDelivery.objects.create(
        subscription=sub,
        outbox_event=victim_outbox,
        event_type="passenger.checked_in",
        payload={"ticket_code": "TK-VICTIM-ONLY", "passenger": "Alice"},
        success=True,
    )
    atk_checkin_outbox = OutboxEvent.objects.create(
        event_type="passenger.checked_in",
        payload={"ticket_code": atk_ticket, "passenger": "Al Bo"},
        status=OutboxStatus.PUBLISHED,
    )
    # Attacker also has a TOP_UP payment (booking=None)
    Payment.objects.create(
        booking=None,
        user=attacker,
        purpose=PaymentPurpose.TOP_UP,
        amount=Decimal("25.00"),
        currency="USD",
        provider="emulated_gateway",
        status=PaymentStatus.SUCCEEDED,
        transaction_id="EMU-TOPUP-GDPR-1",
    )

    # 3. GDPR export for attacker MUST NOT expose victim's private EmailLog, MUST include attacker's TOP_UP
    exported, _dsar = export_user_personal_data(attacker)
    exported_subjects = [e["subject"] for e in exported["email_logs"]]
    assert "Your private password reset" not in exported_subjects
    assert f"Booking {atk_ref} confirmed" in exported_subjects
    assert any(p["transaction_id"] == "EMU-TOPUP-GDPR-1" for p in exported["payments"])

    # 4. GDPR erasure for attacker MUST NOT touch victim's email/idempotency/outbox/delivery,
    #    MUST scrub attacker's ticket_code outbox event & EmailLog.error_message
    erase_user_personal_data(user=attacker, confirm_email=attacker.email)
    victim_private_email.refresh_from_db()
    assert victim_private_email.recipient == victim.email
    assert victim_private_email.subject == "Your private password reset"

    atk_scoped_email.refresh_from_db()
    assert atk_scoped_email.recipient.endswith("@anonymized.local")
    assert "ERASED" in atk_scoped_email.body_preview or "REDACTED" in atk_scoped_email.body_preview
    assert atk_scoped_email.error_message == ""

    victim_idem.refresh_from_db()
    assert victim_idem.response_body == {"passenger": "Alice", "doc": "AB9999"}

    victim_outbox.refresh_from_db()
    assert victim_outbox.payload["ticket_code"] == "TK-VICTIM-ONLY"

    victim_delivery.refresh_from_db()
    assert victim_delivery.payload["ticket_code"] == "TK-VICTIM-ONLY"

    atk_checkin_outbox.refresh_from_db()
    assert atk_checkin_outbox.payload["passenger"] == "[REDACTED_BY_GDPR_ERASURE]"


@pytest.mark.django_db
def test_sec5_copilot_voluntary_rebooking_does_not_farm_loyalty_miles(
    auth_client, users, flight_setup
):
    customer = users["customer"]
    cust = auth_client(customer)
    orig_flight = flight_setup["flight"]
    eco = flight_setup["eco"]

    ConsentRecord.objects.create(
        user=customer, consent_type=ConsentType.AI_COPILOT_PROCESSING, granted=True
    )
    alt_dep = orig_flight.departure_time + timedelta(days=1)
    alt_flight = Flight.objects.create(
        flight_number="DA-SEC5-ALT",
        origin=orig_flight.origin,
        destination=orig_flight.destination,
        airplane=orig_flight.airplane,
        departure_time=alt_dep,
        arrival_time=alt_dep + timedelta(hours=7),
        base_price=Decimal("200.00"),
        gate="G9",
        status=FlightStatus.SCHEDULED,
    )

    b = _create_booking(cust, orig_flight, eco, email=customer.email)
    pay = cust.post(
        "/api/v1/payments/charge/",
        {"booking_reference": b["booking_reference"], "payment_method": "BALANCE"},
        format="json",
    )
    assert pay.status_code == 200
    profile = CustomerProfile.objects.get(user=customer)
    loyalty = LoyaltyAccount.objects.get(customer_profile=profile)
    miles_after_initial = loyalty.miles_balance
    assert miles_after_initial > 0

    ticket = Ticket.objects.get(ticket_code=b["tickets"][0]["ticket_code"])
    proposal = RebookingProposal.objects.create(
        user=customer,
        original_ticket=ticket,
        proposed_flight=alt_flight,
        proposed_seat_type=eco,
        fee_waived=False,
        fare_difference=Decimal("0.00"),
        status=ProposalStatus.PENDING_CONFIRMATION,
        expires_at=timezone.now() + timedelta(minutes=15),
    )

    confirm = cust.post(f"/api/v1/copilot/proposals/{proposal.id}/confirm/", {}, format="json")
    assert confirm.status_code == 200
    loyalty.refresh_from_db()
    assert loyalty.miles_balance == miles_after_initial


@pytest.mark.django_db
def test_sec6_roundtrip_rebook_leg1_then_refund_leg2_no_double_dip(
    auth_client, users, flight_setup
):
    customer = users["customer"]
    CustomerProfile.objects.filter(user=customer).update(balance=Decimal("1000.00"))
    profile = CustomerProfile.objects.get(user=customer)
    loyalty, _ = LoyaltyAccount.objects.get_or_create(customer_profile=profile)
    loyalty.miles_balance = 5000
    loyalty.lifetime_miles = 5000
    loyalty.save(update_fields=["miles_balance", "lifetime_miles"])

    cust = auth_client(customer)
    sup = auth_client(users["supervisor"])

    outbound = flight_setup["flight"]
    eco = flight_setup["eco"]
    ret_dep = outbound.departure_time + timedelta(days=3)
    return_flight = Flight.objects.create(
        flight_number="DA-RT-RET",
        origin=outbound.destination,
        destination=outbound.origin,
        airplane=outbound.airplane,
        departure_time=ret_dep,
        arrival_time=ret_dep + timedelta(hours=7),
        base_price=Decimal("200.00"),
        gate="G2",
        status=FlightStatus.SCHEDULED,
    )
    alt_dep = outbound.departure_time + timedelta(days=1)
    alt_outbound = Flight.objects.create(
        flight_number="DA-RT-ALT",
        origin=outbound.origin,
        destination=outbound.destination,
        airplane=outbound.airplane,
        departure_time=alt_dep,
        arrival_time=alt_dep + timedelta(hours=7),
        base_price=Decimal("200.00"),
        gate="G3",
        status=FlightStatus.SCHEDULED,
    )

    # Round-trip $400 gross, redeem 5,000 miles ($50 off) -> $350 cash paid
    rt = _create_booking(
        cust,
        outbound,
        eco,
        email=customer.email,
        return_flight=return_flight,
        return_seat_type=eco,
        redeem_miles=5000,
    )
    assert Decimal(rt["total_amount"]) == Decimal("350.00")
    pay = cust.post(
        "/api/v1/payments/charge/",
        {"booking_reference": rt["booking_reference"], "payment_method": "BALANCE"},
        format="json",
    )
    assert pay.status_code == 200

    # Disrupt leg 1 via PASSENGER_CHOICE cancellation and rebook leg 1 onto alt_outbound via Copilot proposal
    ConsentRecord.objects.create(
        user=customer, consent_type=ConsentType.AI_COPILOT_PROCESSING, granted=True
    )
    cancel_leg1 = sup.post(
        f"/api/v1/staff/flights/{outbound.id}/cancel/",
        {"resolution_mode": "PASSENGER_CHOICE"},
        format="json",
    )
    assert cancel_leg1.status_code == 200

    t_out = Ticket.objects.get(booking__booking_reference=rt["booking_reference"], flight=outbound)
    t_ret = Ticket.objects.get(booking__booking_reference=rt["booking_reference"], flight=return_flight)

    proposal = RebookingProposal.objects.create(
        user=customer,
        original_ticket=t_out,
        proposed_flight=alt_outbound,
        proposed_seat_type=eco,
        fee_waived=True,
        fare_difference=Decimal("0.00"),
        status=ProposalStatus.PENDING_CONFIRMATION,
        expires_at=timezone.now() + timedelta(minutes=15),
    )
    rebook_resp = cust.post(f"/api/v1/copilot/proposals/{proposal.id}/confirm/", {}, format="json")
    assert rebook_resp.status_code == 200
    t_out.refresh_from_db()
    assert t_out.disruption_resolution == DisruptionResolution.REBOOKED

    # Now cancel return flight (leg 2) -> customer MUST only receive leg 2's prorated share ($175), NOT $350,
    # and MUST NOT get 5,000 redeemed miles refunded!
    bal_before_cancel = CustomerProfile.objects.get(user=customer).balance
    loyalty.refresh_from_db()
    miles_before_cancel = loyalty.miles_balance

    cancel_resp = sup.post(f"/api/v1/staff/flights/{return_flight.id}/cancel/")
    assert cancel_resp.status_code == 200

    profile.refresh_from_db()
    loyalty.refresh_from_db()
    assert profile.balance - bal_before_cancel == Decimal("175.00")
    # 5,000 redeemed miles MUST NOT be refunded; half of the 3,500 accrued miles (1,750) is reversed
    assert loyalty.miles_balance == miles_before_cancel - 1750
    t_ret.refresh_from_db()
    assert t_ret.disruption_resolution == DisruptionResolution.REFUNDED


@pytest.mark.django_db
def test_sec7_crew_pilot_qualification_departed_rest_and_aog_grounding_safety(
    auth_client, users, flight_setup
):
    sup = auth_client(users["supervisor"])
    ci = auth_client(users["checkin"])
    cust = auth_client(users["customer"])
    flight = flight_setup["flight"]
    plane = flight_setup["plane"]
    eco = flight_setup["eco"]

    # 1. Non-pilot (FLIGHT_ATTENDANT) and unrated pilot rejected for CAPTAIN role
    attendant = CrewMember.objects.create(
        employee_code="FA-SEC7",
        first_name="Cabin",
        last_name="Crew",
        role=CrewRole.FLIGHT_ATTENDANT,
        qualified_models=["Boeing 737"],
    )
    unrated_pilot = CrewMember.objects.create(
        employee_code="CP-UNRATED",
        first_name="Unrated",
        last_name="Pilot",
        role=CrewRole.CAPTAIN,
        qualified_models=[],
    )
    rated_pilot = CrewMember.objects.create(
        employee_code="CP-RATED",
        first_name="Rated",
        last_name="Pilot",
        role=CrewRole.CAPTAIN,
        qualified_models=["Boeing 737"],
    )

    r_att = sup.post(
        f"/api/v1/staff/flights/{flight.id}/crew/",
        {"crew_member_id": str(attendant.id), "assigned_role": CrewRole.CAPTAIN},
        format="json",
    )
    assert r_att.status_code == 400

    r_unrated = sup.post(
        f"/api/v1/staff/flights/{flight.id}/crew/",
        {"crew_member_id": str(unrated_pilot.id), "assigned_role": CrewRole.CAPTAIN},
        format="json",
    )
    assert r_unrated.status_code == 400

    # 2. DEPARTED flight enforces 10-hour minimum rest window
    ok_assign = sup.post(
        f"/api/v1/staff/flights/{flight.id}/crew/",
        {"crew_member_id": str(rated_pilot.id), "assigned_role": CrewRole.CAPTAIN},
        format="json",
    )
    assert ok_assign.status_code == 201
    flight.status = FlightStatus.DEPARTED
    flight.save(update_fields=["status"])

    next_flight = Flight.objects.create(
        flight_number="DA-SEC7-NEXT",
        origin=flight.destination,
        destination=flight.origin,
        airplane=plane,
        departure_time=flight.arrival_time + timedelta(hours=2),
        arrival_time=flight.arrival_time + timedelta(hours=8),
        base_price=Decimal("200.00"),
        gate="G1",
        status=FlightStatus.SCHEDULED,
    )
    rest_conflict = sup.post(
        f"/api/v1/staff/flights/{next_flight.id}/crew/",
        {"crew_member_id": str(rated_pilot.id), "assigned_role": CrewRole.CAPTAIN},
        format="json",
    )
    assert rest_conflict.status_code == 409

    # Restore flight to SCHEDULED for AOG tests, create a 2-passenger paid booking first
    flight.status = FlightStatus.SCHEDULED
    flight.save(update_fields=["status"])
    paid_b = _create_booking(
        cust,
        flight,
        eco,
        email=users["customer"].email,
        passengers=[
            {"first_name": "Unchecked", "last_name": "Pax", "document_number": "UP1"},
            {"first_name": "Checked", "last_name": "Pax", "document_number": "CP1"},
        ],
    )
    assert (
        cust.post(
            "/api/v1/payments/charge/",
            {"booking_reference": paid_b["booking_reference"], "payment_method": "BALANCE"},
            format="json",
        ).status_code
        == 200
    )
    ticket_code = paid_b["tickets"][0]["ticket_code"]
    checked_in_code = paid_b["tickets"][1]["ticket_code"]
    # Check in passenger 2 while aircraft is still ACTIVE
    assert ci.post("/api/v1/staff/checkin/", {"ticket_code": checked_in_code}, format="json").status_code == 200

    # 3. Open AOG_CRITICAL log grounds aircraft and blocks manual ACTIVE override (409)
    aog_log = sup.post(
        "/api/v1/staff/maintenance/",
        {
            "airplane_id": str(plane.id),
            "check_type": MaintenanceCheckType.UNSCHEDULED,
            "severity": MaintenanceSeverity.AOG_CRITICAL,
            "status": MaintenanceStatus.IN_PROGRESS,
            "description": "Engine bleed leak",
        },
        format="json",
    )
    assert aog_log.status_code == 201
    plane.refresh_from_db()
    assert plane.operational_status == AirplaneOperationalStatus.GROUNDED

    override_blocked = sup.patch(
        f"/api/v1/staff/airplanes/{plane.id}/status/",
        {"operational_status": AirplaneOperationalStatus.ACTIVE},
        format="json",
    )
    assert override_blocked.status_code == 409

    # 4. GROUNDED aircraft blocks booking, online check-in, staff check-in, and boarding pass PDF
    assert (
        cust.post(
            "/api/v1/bookings/",
            {
                "flight_id": str(flight.id),
                "seat_type_id": str(eco.id),
                "contact_email": users["customer"].email,
                "passengers": [{"first_name": "G", "last_name": "Blocked", "document_number": "GB1"}],
            },
            format="json",
        ).status_code
        == 400
    )
    assert cust.post(f"/api/v1/cabinet/tickets/{ticket_code}/check-in/").status_code == 400
    assert ci.post("/api/v1/staff/checkin/", {"ticket_code": ticket_code}, format="json").status_code == 400
    bp_resp = cust.get(f"/api/v1/cabinet/tickets/{checked_in_code}/boarding-pass.pdf")
    assert bp_resp.status_code == 400
    assert "airworthy" in str(bp_resp.data.get("detail", "")).lower()

    # 5. Completing AOG log and manually grounding: routine SCHEDULED check must NOT un-ground plane
    MaintenanceLog.objects.filter(pk=aog_log.data["id"]).update(status=MaintenanceStatus.COMPLETED)
    assert (
        sup.patch(
            f"/api/v1/staff/airplanes/{plane.id}/status/",
            {"operational_status": AirplaneOperationalStatus.GROUNDED},
            format="json",
        ).status_code
        == 200
    )
    routine = sup.post(
        "/api/v1/staff/maintenance/",
        {
            "airplane_id": str(plane.id),
            "check_type": MaintenanceCheckType.A_CHECK,
            "severity": MaintenanceSeverity.ROUTINE,
            "status": MaintenanceStatus.SCHEDULED,
            "description": "Routine A-check",
        },
        format="json",
    )
    assert routine.status_code == 201
    plane.refresh_from_db()
    assert plane.operational_status == AirplaneOperationalStatus.GROUNDED


@pytest.mark.django_db
def test_sec8_throttle_num_proxies_and_stripe_webhook_exempt():
    assert settings.REST_FRAMEWORK.get("NUM_PROXIES", 0) >= 1
    assert StripeWebhookView.throttle_classes == []

    nginx_conf = (Path(settings.BASE_DIR).parent / "nginx" / "nginx.prod.conf").read_text(encoding="utf-8")
    assert "location = /api/v1/payments/webhooks/stripe/" in nginx_conf


@pytest.mark.django_db
def test_sec10_jwt_refresh_syncs_demoted_role_logout_ownership_and_email_lowercase(
    api_client, auth_client, users
):
    # 1. Mixed-case email is fully lowercased on User.objects.create_user and login
    mixed_user = User.objects.create_user(
        email="Alice.Mixed@Example.COM",
        password="Password123!",
        role=UserRole.SUPERVISOR,
    )
    assert mixed_user.email == "alice.mixed@example.com"

    login_resp = api_client.post(
        "/api/v1/auth/login/",
        {"email": "ALICE.MIXED@EXAMPLE.COM", "password": "Password123!"},
        format="json",
    )
    assert login_resp.status_code == 200
    refresh_str = login_resp.data["refresh"]
    assert AccessToken(login_resp.data["access"])["role"] == UserRole.SUPERVISOR

    # 2. Demote user in DB -> refresh MUST emit CUSTOMER role, NOT stale SUPERVISOR
    mixed_user.role = UserRole.CUSTOMER
    mixed_user.is_superuser = False
    mixed_user.save(update_fields=["role", "is_superuser"])

    refreshed = api_client.post("/api/v1/auth/refresh/", {"refresh": refresh_str}, format="json")
    assert refreshed.status_code == 200
    new_access = AccessToken(refreshed.data["access"])
    assert new_access["role"] == UserRole.CUSTOMER
    assert new_access["is_superuser"] is False

    # 3. Deactivating user rejects subsequent refresh with 401
    mixed_user.is_active = False
    mixed_user.save(update_fields=["is_active"])
    dead_refresh = api_client.post(
        "/api/v1/auth/refresh/", {"refresh": refreshed.data["refresh"]}, format="json"
    )
    assert dead_refresh.status_code == 401

    # 4. LogoutView rejects blacklisting another user's refresh token (403)
    victim_refresh = str(RefreshToken.for_user(users["supervisor"]))
    cust_client = auth_client(users["customer"])
    cross_logout = cust_client.post(
        "/api/v1/auth/logout/", {"refresh": victim_refresh}, format="json"
    )
    assert cross_logout.status_code == 403


@pytest.mark.django_db
def test_v132_rolling_schedule_prefers_active_plane_and_prod_defaults_disabled(flight_setup):
    plane_active = flight_setup["plane"]
    plane_maint = Airplane.objects.create(
        registration_number="AAA-MAINT-1",
        model_name="Boeing 737",
        total_capacity=5,
        operational_status=AirplaneOperationalStatus.IN_MAINTENANCE,
    )
    plane_grounded = Airplane.objects.create(
        registration_number="TEST-GND-1",
        model_name="Boeing 737",
        total_capacity=5,
        operational_status=AirplaneOperationalStatus.GROUNDED,
    )
    planes_by_reg = {
        plane_active.registration_number: plane_active,
        plane_maint.registration_number: plane_maint,
        plane_grounded.registration_number: plane_grounded,
    }
    fallback_planes = [plane_maint, plane_active]

    # When preferred plane is GROUNDED and both IN_MAINTENANCE and ACTIVE exist, prefer ACTIVE
    assert (
        _select_airworthy_plane(plane_grounded.registration_number, planes_by_reg, fallback_planes)
        == plane_active
    )
    # When preferred plane is IN_MAINTENANCE and an ACTIVE fallback exists, prefer ACTIVE
    assert (
        _select_airworthy_plane(plane_maint.registration_number, planes_by_reg, fallback_planes)
        == plane_active
    )
    # When no ACTIVE plane exists, fall back to IN_MAINTENANCE (never GROUNDED)
    assert (
        _select_airworthy_plane(plane_grounded.registration_number, planes_by_reg, [plane_maint])
        == plane_maint
    )

    prod_py = (Path(settings.BASE_DIR) / "config" / "settings" / "prod.py").read_text(encoding="utf-8")
    assert 'ROLLING_FLIGHT_SCHEDULE_ENABLED", "0"' in prod_py
