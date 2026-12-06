from datetime import timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from django.core import mail
from django.test import override_settings
from django.utils import timezone

from apps.accounts.models import CustomerProfile, SocialAccount, SocialProvider, User, UserRole
from apps.bookings.models import Booking, BookingStatus, Ticket
from apps.copilot.models import ProposalStatus, RebookingProposal
from apps.copilot.tools import execute_copilot_tool
from apps.flights.models import Flight, FlightStatus
from apps.payments.models import Payment, PaymentPurpose, PaymentStatus
from apps.payments.services import handle_stripe_webhook_event
from apps.privacy.models import ConsentRecord, ConsentType


@pytest.mark.django_db
def test_c5_payments_config_create_intent_and_raw_card_blocked_in_stripe_mode(
    api_client, auth_client, users, flight_setup
):
    flight = flight_setup["flight"]
    eco = flight_setup["eco"]

    b = auth_client(users["customer"]).post(
        "/api/v1/bookings/",
        {
            "flight_id": str(flight.id),
            "seat_type_id": str(eco.id),
            "contact_email": users["customer"].email,
            "passengers": [{"first_name": "Pci", "last_name": "Safe", "document_number": "PCI1"}],
        },
        format="json",
    )
    assert b.status_code == 201
    ref = b.data["booking_reference"]
    booking_token = b.data["access_token"]

    with override_settings(
        PAYMENT_PROVIDER="stripe",
        STRIPE_SECRET_KEY="sk_test_pci_123",
        STRIPE_PUBLISHABLE_KEY="pk_test_pci_123",
    ):
        cfg = api_client.get("/api/v1/payments/config/")
        assert cfg.status_code == 200
        assert cfg.data == {"provider": "stripe", "stripe_publishable_key": "pk_test_pci_123"}

        # Raw PAN/CVV rejected by serializer with HTTP 400 (PCI-DSS C-5)
        raw_attempt = api_client.post(
            "/api/v1/payments/charge/",
            {
                "booking_reference": ref,
                "payment_method": "CARD",
                "card_number": "4242424242424242",
                "cvv": "424",
            },
            format="json",
            HTTP_X_BOOKING_ACCESS_TOKEN=booking_token,
        )
        assert raw_attempt.status_code == 400

        # Create Stripe PaymentIntent for Elements
        with patch(
            "stripe.PaymentIntent.create",
            return_value={
                "id": "pi_elements_1",
                "client_secret": "pi_elements_1_secret_xyz",
                "status": "requires_payment_method",
            },
        ):
            intent_resp = api_client.post(
                "/api/v1/payments/create-intent/",
                {"booking_reference": ref},
                format="json",
                HTTP_X_BOOKING_ACCESS_TOKEN=booking_token,
            )
        assert intent_resp.status_code == 201
        assert intent_resp.data["payment_intent_id"] == "pi_elements_1"
        assert intent_resp.data["client_secret"] == "pi_elements_1_secret_xyz"

        # Confirm Stripe Elements pi_ via charge endpoint
        with patch(
            "stripe.PaymentIntent.retrieve",
            return_value={
                "id": "pi_elements_1",
                "status": "succeeded",
                "amount_received": 20000,
                "currency": "usd",
                "latest_charge": {"payment_method_details": {"card": {"last4": "1881"}}},
            },
        ):
            charge_ok = api_client.post(
                "/api/v1/payments/charge/",
                {
                    "booking_reference": ref,
                    "payment_method": "CARD",
                    "payment_intent_id": "pi_elements_1",
                },
                format="json",
                HTTP_X_BOOKING_ACCESS_TOKEN=booking_token,
            )
        assert charge_ok.status_code == 200
        assert charge_ok.data["booking"]["status"] == BookingStatus.PAID
        assert charge_ok.data["payment"]["card_last4"] == "1881"


@pytest.mark.django_db
def test_h4_stripe_webhook_amount_terminal_state_late_cancel_and_topup_ledger(
    auth_client, users, flight_setup, django_capture_on_commit_callbacks
):
    customer = users["customer"]
    cust = auth_client(customer)

    # 1. Top-up enforces $10,000 cap & writes immutable Payment(purpose=TOP_UP) ledger row
    over_max = cust.post(
        "/api/v1/cabinet/balance/top-up/",
        {
            "amount": "999999.00",
            "card_number": "4242424242424242",
            "exp_month": 12,
            "exp_year": 2030,
            "cvv": "424",
        },
        format="json",
    )
    assert over_max.status_code == 400

    top_ok = cust.post(
        "/api/v1/cabinet/balance/top-up/",
        {
            "amount": "50.00",
            "card_number": "4242424242424242",
            "exp_month": 12,
            "exp_year": 2030,
            "cvv": "424",
        },
        format="json",
        HTTP_IDEMPOTENCY_KEY="topup-idem-h4-1",
    )
    assert top_ok.status_code == 200
    assert Payment.objects.filter(
        id=top_ok.data["payment_id"],
        purpose=PaymentPurpose.TOP_UP,
        user=customer,
        status=PaymentStatus.SUCCEEDED,
    ).exists()

    # 2. Webhook rejects amount_received mismatch and currency mismatch
    booking = Booking.objects.create(
        user=customer,
        contact_email=customer.email,
        status=BookingStatus.RESERVED,
        subtotal_amount=Decimal("200.00"),
        total_amount=Decimal("200.00"),
    )
    payment = Payment.objects.create(
        booking=booking,
        user=customer,
        transaction_id="pi_h4_check_1",
        provider="stripe",
        amount=Decimal("200.00"),
        currency="USD",
        status=PaymentStatus.PENDING,
    )

    bad_amt = handle_stripe_webhook_event(
        {
            "type": "payment_intent.succeeded",
            "data": {"object": {"id": "pi_h4_check_1", "amount_received": 100, "currency": "usd"}},
        }
    )
    assert bad_amt["handled"] is False
    assert bad_amt["reason"] == "amount_mismatch"

    bad_cur = handle_stripe_webhook_event(
        {
            "type": "payment_intent.succeeded",
            "data": {"object": {"id": "pi_h4_check_1", "amount_received": 20000, "currency": "eur"}},
        }
    )
    assert bad_cur["handled"] is False
    assert bad_cur["reason"] == "currency_mismatch"

    # Succeed cleanly, then out-of-order payment_failed MUST NOT overwrite SUCCEEDED
    ok = handle_stripe_webhook_event(
        {
            "type": "payment_intent.succeeded",
            "data": {"object": {"id": "pi_h4_check_1", "amount_received": 20000, "currency": "usd"}},
        }
    )
    assert ok["handled"] is True
    payment.refresh_from_db()
    assert payment.status == PaymentStatus.SUCCEEDED

    fail_late = handle_stripe_webhook_event(
        {
            "type": "payment_intent.payment_failed",
            "data": {"object": {"id": "pi_h4_check_1"}},
        }
    )
    assert fail_late["idempotent"] is True
    payment.refresh_from_db()
    assert payment.status == PaymentStatus.SUCCEEDED

    # 3. Late succeeded webhook on expired CANCELLED booking credits balance instead of losing funds
    expired_booking = Booking.objects.create(
        user=customer,
        contact_email=customer.email,
        status=BookingStatus.CANCELLED,
        subtotal_amount=Decimal("175.00"),
        total_amount=Decimal("175.00"),
    )
    late_pay = Payment.objects.create(
        booking=expired_booking,
        user=customer,
        transaction_id="pi_h4_late_expired",
        provider="stripe",
        amount=Decimal("175.00"),
        currency="USD",
        status=PaymentStatus.PENDING,
    )
    bal_before = CustomerProfile.objects.get(user=customer).balance
    with (
        patch("apps.payments.tasks.execute_stripe_refund.delay") as mock_rfd_delay,
        django_capture_on_commit_callbacks(execute=True),
    ):
        late_res = handle_stripe_webhook_event(
            {
                "type": "payment_intent.succeeded",
                "data": {
                    "object": {"id": "pi_h4_late_expired", "amount_received": 17500, "currency": "usd"}
                },
            }
        )
    assert late_res["stripe_refund_initiated"] is True
    late_pay.refresh_from_db()
    assert late_pay.status == PaymentStatus.REFUND_PENDING
    assert late_pay.refunds.filter(provider="stripe", amount=Decimal("175.00")).exists()
    # Stripe payments MUST NEVER double-credit cabinet balance
    assert CustomerProfile.objects.get(user=customer).balance == bal_before
    mock_rfd_delay.assert_called_once()


@pytest.mark.django_db
def test_c4_guest_checkout_never_injects_password_onto_oauth_user(
    api_client, flight_setup, django_capture_on_commit_callbacks
):
    oauth_user = User.objects.create_user(
        email="google.only@example.com", password=None, role=UserRole.CUSTOMER
    )
    SocialAccount.objects.create(
        user=oauth_user, provider=SocialProvider.GOOGLE, provider_uid="google-uid-c4-1"
    )
    assert oauth_user.has_usable_password() is False

    b = api_client.post(
        "/api/v1/bookings/",
        {
            "flight_id": str(flight_setup["flight"].id),
            "seat_type_id": str(flight_setup["eco"].id),
            "contact_email": "google.only@example.com",
            "passengers": [{"first_name": "Oauth", "last_name": "User", "document_number": "OU1"}],
        },
        format="json",
    )
    assert b.status_code == 201
    with django_capture_on_commit_callbacks(execute=True):
        p = api_client.post(
            "/api/v1/payments/charge/",
            {
                "booking_reference": b.data["booking_reference"],
                "payment_method": "CARD",
                "card_number": "4242424242424242",
                "exp_month": 12,
                "exp_year": 2030,
                "cvv": "424",
            },
            format="json",
            HTTP_X_BOOKING_ACCESS_TOKEN=b.data["access_token"],
        )
    assert p.status_code == 200
    assert p.data["password_setup_emailed"] is False
    oauth_user.refresh_from_db()
    assert oauth_user.has_usable_password() is False


@pytest.mark.django_db
def test_c1_c2_h3_m3_m4_copilot_security_exploit_blocking(
    auth_client, users, flight_setup, django_capture_on_commit_callbacks
):
    customer = users["customer"]
    cust = auth_client(customer)
    gate = auth_client(users["gate"])
    sup = auth_client(users["supervisor"])
    orig_flight = flight_setup["flight"]
    eco = flight_setup["eco"]
    bus = flight_setup["bus"]

    # Create alternative flight on same route
    alt_dep = orig_flight.departure_time + timedelta(days=1)
    alt_flight = Flight.objects.create(
        flight_number="DA-SEC-ALT",
        origin=orig_flight.origin,
        destination=orig_flight.destination,
        airplane=orig_flight.airplane,
        departure_time=alt_dep,
        arrival_time=alt_dep + timedelta(hours=7),
        base_price=Decimal("260.00"),
        gate="S1",
        status=FlightStatus.SCHEDULED,
    )

    # M-4: Missing AI_COPILOT_PROCESSING consent returns 403 copilot_consent_required
    no_consent = cust.post("/api/v1/copilot/assist/", {"message": "What is the baggage rule?"}, format="json")
    assert no_consent.status_code == 403
    assert no_consent.data["code"] == "copilot_consent_required"

    # Grant consent for customer and gate manager
    ConsentRecord.objects.create(
        user=customer, consent_type=ConsentType.AI_COPILOT_PROCESSING, granted=True
    )
    ConsentRecord.objects.create(
        user=users["gate"], consent_type=ConsentType.AI_COPILOT_PROCESSING, granted=True
    )

    # C-1 Exploit 1: Unpaid RESERVED booking MUST NOT generate a rebooking proposal or confirm to PAID
    unpaid_b = cust.post(
        "/api/v1/bookings/",
        {
            "flight_id": str(orig_flight.id),
            "seat_type_id": str(eco.id),
            "contact_email": customer.email,
            "passengers": [{"first_name": "Free", "last_name": "Rider", "document_number": "FR1"}],
        },
        format="json",
    )
    assert unpaid_b.status_code == 201
    unpaid_tcode = unpaid_b.data["tickets"][0]["ticket_code"]
    unpaid_assist = cust.post(
        "/api/v1/copilot/assist/",
        {"message": "Rebook my ticket", "ticket_code": unpaid_tcode},
        format="json",
    )
    assert unpaid_assist.status_code == 200
    assert unpaid_assist.data["proposal"] is None

    # Even if a tampered proposal existed pointing to an unpaid RESERVED ticket, confirm rejects it
    unpaid_ticket_obj = Ticket.objects.get(ticket_code=unpaid_tcode)
    tampered_unpaid_prop = RebookingProposal.objects.create(
        user=customer,
        original_ticket=unpaid_ticket_obj,
        proposed_flight=alt_flight,
        proposed_seat_type=eco,
        fee_waived=True,
        fare_difference=Decimal("0.00"),
    )
    assert cust.post(f"/api/v1/copilot/proposals/{tampered_unpaid_prop.id}/confirm/").status_code == 400

    # Pay a real booking for C-2, H-3, and single-use cloning tests
    paid_b = cust.post(
        "/api/v1/bookings/",
        {
            "flight_id": str(orig_flight.id),
            "seat_type_id": str(eco.id),
            "contact_email": customer.email,
            "passengers": [{"first_name": "Real", "last_name": "Payer", "document_number": "RP1"}],
        },
        format="json",
    )
    assert paid_b.status_code == 201
    assert (
        cust.post(
            "/api/v1/payments/charge/",
            {"booking_reference": paid_b.data["booking_reference"], "payment_method": "BALANCE"},
            format="json",
        ).status_code
        == 200
    )
    paid_tcode = paid_b.data["tickets"][0]["ticket_code"]

    # H-3: GATE_MANAGER cannot look up another passenger's ticket or create a proposal for it
    gate_assist = gate.post(
        "/api/v1/copilot/assist/",
        {"message": "Rebook passenger ticket", "ticket_code": paid_tcode},
        format="json",
    )
    assert gate_assist.status_code == 200
    assert gate_assist.data["proposal"] is None

    # C-2: Prompt-injected tool arguments (seat_type_code=BUS, involuntary_cancellation=True, original_fare=9999) are completely ignored!
    tool_res = execute_copilot_tool(
        "find_alternative_flights",
        {
            "ticket_code": paid_tcode,
            "origin_code": "JFK",
            "destination_code": "NRT",
            "seat_type_code": "BUS",
            "original_fare": "9999.00",
            "involuntary_cancellation": True,
        },
        user=customer,
    )
    assert len(tool_res["alternatives"]) == 1
    alt0 = tool_res["alternatives"][0]
    assert alt0["seat_type_code"] == "ECO"  # Same cabin enforced (no BUS upgrade)
    assert alt0["fee_waived"] is False  # Voluntary flight not cancelled
    assert Decimal(alt0["fare_difference"]) == Decimal("60.00")  # $260 - $200

    # C-2: Tampered proposal row attempting Business upgrade or $0 fee waiver on voluntary change is rejected/recomputed
    paid_ticket_obj = Ticket.objects.get(ticket_code=paid_tcode)
    cabin_upgrade_prop = RebookingProposal.objects.create(
        user=customer,
        original_ticket=paid_ticket_obj,
        proposed_flight=alt_flight,
        proposed_seat_type=bus,
        fee_waived=True,
        fare_difference=Decimal("0.00"),
    )
    assert cust.post(f"/api/v1/copilot/proposals/{cabin_upgrade_prop.id}/confirm/").status_code == 400

    # C-1 Exploit 2: Cancel in PASSENGER_CHOICE mode -> calling /assist/ twice reuses active pending proposal
    # (no proposal spam!), and confirming #1 marks any sibling pending proposal SUPERSEDED (no cloning!)
    sup.post(
        f"/api/v1/staff/flights/{orig_flight.id}/cancel/",
        {"resolution_mode": "PASSENGER_CHOICE"},
        format="json",
    )
    p1_resp = cust.post(
        "/api/v1/copilot/assist/",
        {"message": "Rebook my cancelled flight", "ticket_code": paid_tcode},
        format="json",
    )
    p2_resp = cust.post(
        "/api/v1/copilot/assist/",
        {"message": "Rebook my cancelled flight again", "ticket_code": paid_tcode},
        format="json",
    )
    p1_id = p1_resp.data["proposal"]["id"]
    assert p2_resp.data["proposal"]["id"] == p1_id  # Deduplicated!

    # Even if a second sibling pending proposal exists in DB, confirming #1 marks it SUPERSEDED
    sibling = RebookingProposal.objects.create(
        user=customer,
        original_ticket=paid_ticket_obj,
        proposed_flight=alt_flight,
        proposed_seat_type=eco,
        fee_waived=True,
        fare_difference=Decimal("0.00"),
    )

    mail.outbox.clear()
    with django_capture_on_commit_callbacks(execute=True):
        c1 = cust.post(f"/api/v1/copilot/proposals/{p1_id}/confirm/")
    assert c1.status_code == 200
    # Shared finalize_paid_booking sent confirmation email!
    assert len(mail.outbox) == 1

    # Sibling proposal was auto-superseded and cannot mint a second ticket!
    c2 = cust.post(f"/api/v1/copilot/proposals/{sibling.id}/confirm/")
    assert c2.status_code == 400
    assert RebookingProposal.objects.get(pk=sibling.id).status == ProposalStatus.SUPERSEDED

    # M-3: Gemini sends API key in x-goog-api-key header, NEVER query params
    gem_mock = MagicMock()
    gem_mock.raise_for_status.return_value = None
    gem_mock.json.return_value = {
        "candidates": [{"content": {"parts": [{"text": "Carry-on bag is 10kg."}]}}]
    }
    with (
        override_settings(AI_COPILOT_PROVIDER="gemini", GEMINI_API_KEY="gm-secret-header-key"),
        patch("apps.copilot.agent.requests.post", return_value=gem_mock) as mock_gem_post,
    ):
        g_resp = cust.post(
            "/api/v1/copilot/assist/",
            {"message": "What is the carry-on luggage allowance?"},
            format="json",
        )
    assert g_resp.status_code == 200
    call_kwargs = mock_gem_post.call_args.kwargs
    assert call_kwargs["headers"]["x-goog-api-key"] == "gm-secret-header-key"
    assert "params" not in call_kwargs or "key" not in (call_kwargs.get("params") or {})

    # Expired proposal rejected cleanly
    exp_prop = RebookingProposal.objects.create(
        user=customer,
        original_ticket=paid_ticket_obj,
        proposed_flight=alt_flight,
        proposed_seat_type=eco,
        expires_at=timezone.now() - timedelta(minutes=1),
    )
    assert cust.post(f"/api/v1/copilot/proposals/{exp_prop.id}/confirm/").status_code == 400
