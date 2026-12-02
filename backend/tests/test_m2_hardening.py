from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.cache import cache
from django.utils import timezone

from apps.accounts.models import CustomerProfile, User, UserRole
from apps.bookings.models import (
    Booking,
    BookingStatus,
    Discount,
    DiscountType,
    Ticket,
    TicketStatus,
)
from apps.bookings.tasks import expire_unpaid_bookings
from apps.fleet.models import Airplane, AirplaneSeatConfig, SeatType
from apps.flights.analytics import compute_supervisor_analytics
from apps.flights.models import Flight, FlightStatus
from apps.flights.seat_map import generate_cabin_layout
from apps.flights.services import cancel_flight_and_refund
from apps.loyalty.models import LoyaltyAccount, LoyaltyTier, MilesTransaction, MilesTransactionType
from apps.payments.models import Payment, PaymentStatus


@pytest.mark.django_db
def test_c3_booking_detail_requires_owner_staff_or_signed_guest_token(
    api_client, auth_client, users, flight_setup
):
    flight = flight_setup["flight"]
    eco = flight_setup["eco"]

    create_resp = api_client.post(
        "/api/v1/bookings/",
        {
            "flight_id": str(flight.id),
            "seat_type_id": str(eco.id),
            "contact_email": "guest.c3@example.com",
            "passengers": [{"first_name": "Guest", "last_name": "C3", "document_number": "C3-111"}],
        },
        format="json",
    )
    assert create_resp.status_code == 201
    ref = create_resp.data["booking_reference"]
    token = create_resp.data["access_token"]
    assert len(ref) >= 15  # >= 48-bit entropy

    # Anonymous without token -> 401
    assert api_client.get(f"/api/v1/bookings/{ref}/").status_code == 401
    # Anonymous with bogus token -> 401
    assert api_client.get(f"/api/v1/bookings/{ref}/?access_token=bogus").status_code == 401
    # Unrelated authenticated customer -> 403
    assert auth_client(users["customer"]).get(f"/api/v1/bookings/{ref}/").status_code == 403
    # Valid signed guest token (query or header) -> 200
    assert api_client.get(f"/api/v1/bookings/{ref}/?access_token={token}").status_code == 200
    assert (
        api_client.get(f"/api/v1/bookings/{ref}/", HTTP_X_BOOKING_ACCESS_TOKEN=token).status_code
        == 200
    )
    # Gate Manager+ staff -> 200
    assert auth_client(users["gate"]).get(f"/api/v1/bookings/{ref}/").status_code == 200


@pytest.mark.django_db
def test_c4_blocks_staff_miles_theft_anonymous_gold_promo_and_staff_email_spoof(
    api_client, auth_client, users, flight_setup
):
    customer = users["customer"]
    profile, _ = CustomerProfile.objects.get_or_create(user=customer)
    loyalty, _ = LoyaltyAccount.objects.get_or_create(
        customer_profile=profile,
        defaults={"tier": LoyaltyTier.GOLD, "miles_balance": 10_000, "lifetime_miles": 40_000},
    )
    loyalty.tier = LoyaltyTier.GOLD
    loyalty.miles_balance = 10_000
    loyalty.lifetime_miles = 40_000
    loyalty.save()

    Discount.objects.create(
        code="GOLD20",
        discount_type=DiscountType.PERCENT,
        value=Decimal("20.00"),
        is_active=True,
        min_loyalty_tier=LoyaltyTier.GOLD,
    )

    flight = flight_setup["flight"]
    eco = flight_setup["eco"]

    # 1. GATE_MANAGER cannot steal victim customer's loyalty miles via contact_email
    staff_theft = auth_client(users["gate"]).post(
        "/api/v1/bookings/",
        {
            "flight_id": str(flight.id),
            "seat_type_id": str(eco.id),
            "contact_email": customer.email,
            "redeem_miles": 5000,
            "passengers": [{"first_name": "Evil", "last_name": "Staff", "document_number": "S1"}],
        },
        format="json",
    )
    assert staff_theft.status_code == 400
    loyalty.refresh_from_db()
    assert loyalty.miles_balance == 10_000

    # 2. Anonymous caller supplying GOLD customer's email cannot steal GOLD20 tier discount
    anon_promo = api_client.post(
        "/api/v1/bookings/",
        {
            "flight_id": str(flight.id),
            "seat_type_id": str(eco.id),
            "contact_email": customer.email,
            "discount_code": "GOLD20",
            "passengers": [{"first_name": "Anon", "last_name": "Spoof", "document_number": "A1"}],
        },
        format="json",
    )
    assert anon_promo.status_code == 400

    # 3. Anonymous caller cannot bind booking to a staff account email
    staff_email = api_client.post(
        "/api/v1/bookings/",
        {
            "flight_id": str(flight.id),
            "seat_type_id": str(eco.id),
            "contact_email": users["supervisor"].email,
            "passengers": [{"first_name": "Anon", "last_name": "Staff", "document_number": "A2"}],
        },
        format="json",
    )
    assert staff_email.status_code == 400


@pytest.mark.django_db
def test_m2_seat_hold_dos_caps_validation_and_no_auto_assign_steal(api_client, flight_setup):
    cache.clear()
    flight = flight_setup["flight"]
    eco = flight_setup["eco"]

    # Non-integer ttl_seconds returns clean 400 (never 500 ValueError)
    bad_ttl = api_client.post(
        f"/api/v1/flights/{flight.id}/seat-holds/",
        {"seat_numbers": ["2A"], "ttl_seconds": "not-a-number"},
        format="json",
    )
    assert bad_ttl.status_code == 400

    # More than 6 seats per request rejected (400)
    too_many = api_client.post(
        f"/api/v1/flights/{flight.id}/seat-holds/",
        {"seat_numbers": ["2A", "2B", "2C", "3A", "3B", "3C", "4A"]},
        format="json",
    )
    assert too_many.status_code == 400

    # Hold ALL 3 Economy seats for Shopper A -> Shopper B auto-assign MUST NOT steal them!
    hold_all_eco = api_client.post(
        f"/api/v1/flights/{flight.id}/seat-holds/",
        {"seat_numbers": ["2A", "2B", "2C"], "ttl_seconds": 999},
        format="json",
    )
    assert hold_all_eco.status_code == 200
    assert hold_all_eco.data["expires_in_seconds"] <= 600  # Server-clamped TTL

    steal_auto = api_client.post(
        "/api/v1/bookings/",
        {
            "flight_id": str(flight.id),
            "seat_type_id": str(eco.id),
            "contact_email": "auto.stealer@example.com",
            "passengers": [{"first_name": "Auto", "last_name": "Steal", "document_number": "AS1"}],
        },
        format="json",
    )
    assert steal_auto.status_code == 400


@pytest.mark.django_db
def test_m5_boarding_pass_rejects_unpaid_and_cancelled_and_caches_etag(
    auth_client, users, flight_setup
):
    cache.clear()
    cust = auth_client(users["customer"])
    flight = flight_setup["flight"]
    eco = flight_setup["eco"]

    b = cust.post(
        "/api/v1/bookings/",
        {
            "flight_id": str(flight.id),
            "seat_type_id": str(eco.id),
            "contact_email": users["customer"].email,
            "passengers": [{"first_name": "Bp", "last_name": "Check", "document_number": "BP1"}],
        },
        format="json",
    )
    assert b.status_code == 201
    tcode = b.data["tickets"][0]["ticket_code"]

    # RESERVED unpaid ticket MUST NOT issue a QR boarding pass
    unpaid = cust.get(f"/api/v1/cabinet/tickets/{tcode}/boarding-pass.pdf")
    assert unpaid.status_code == 400

    # Pay booking -> boarding pass succeeds with ETag & 304 conditional cache
    pay = cust.post(
        "/api/v1/payments/charge/",
        {"booking_reference": b.data["booking_reference"], "payment_method": "BALANCE"},
        format="json",
    )
    assert pay.status_code == 200
    ok = cust.get(f"/api/v1/cabinet/tickets/{tcode}/boarding-pass.pdf")
    assert ok.status_code == 200
    assert ok.content.startswith(b"%PDF-")
    etag = ok["ETag"]
    not_mod = cust.get(
        f"/api/v1/cabinet/tickets/{tcode}/boarding-pass.pdf",
        HTTP_IF_NONE_MATCH=etag,
    )
    assert not_mod.status_code == 304

    # CANCELLED ticket MUST NOT issue a QR boarding pass
    Ticket.objects.filter(ticket_code=tcode).update(status=TicketStatus.CANCELLED)
    cancelled = cust.get(f"/api/v1/cabinet/tickets/{tcode}/boarding-pass.pdf")
    assert cancelled.status_code == 400


@pytest.mark.django_db
def test_domain_bugs_roundtrip_cancel_expired_miles_promo_freeze_analytics_and_cabin_layout(
    auth_client, users, flight_setup
):
    cache.clear()
    customer = users["customer"]
    cust = auth_client(customer)
    checkin = auth_client(users["checkin"])
    outbound = flight_setup["flight"]
    eco = flight_setup["eco"]
    bus = flight_setup["bus"]

    # 1. BUS/FST cabin layout uses 4 columns (A-D, aisle_after=2)
    big_plane = Airplane.objects.create(
        registration_number="DA-LAYOUT", model_name="Boeing 787", total_capacity=20
    )
    fst = SeatType.objects.create(code="FST", name="First", price_multiplier=Decimal("3.50"))
    AirplaneSeatConfig.objects.create(airplane=big_plane, seat_type=fst, seat_count=4)
    AirplaneSeatConfig.objects.create(airplane=big_plane, seat_type=bus, seat_count=4)
    AirplaneSeatConfig.objects.create(airplane=big_plane, seat_type=eco, seat_count=12)
    layout_flight = Flight.objects.create(
        flight_number="DA-LAY1",
        origin=outbound.origin,
        destination=outbound.destination,
        airplane=big_plane,
        departure_time=outbound.departure_time + timedelta(days=1),
        arrival_time=outbound.departure_time + timedelta(days=1, hours=6),
        base_price=Decimal("200.00"),
        gate="L1",
    )
    layout = generate_cabin_layout(layout_flight)
    fst_row = next(r for r in layout.rows if r["seat_type_code"] == "FST")
    bus_row = next(r for r in layout.rows if r["seat_type_code"] == "BUS")
    eco_row = next(r for r in layout.rows if r["seat_type_code"] == "ECO")
    assert len(fst_row["seats"]) == 4 and fst_row["aisle_after"] == 2
    assert len(bus_row["seats"]) == 4 and bus_row["aisle_after"] == 2
    assert len(eco_row["seats"]) == 6 and eco_row["aisle_after"] == 3

    # 2. Round-trip partial cancellation: prorated refund, return leg remains PAID & check-in-able
    ret_flight = Flight.objects.create(
        flight_number="DA-RET9",
        origin=outbound.destination,
        destination=outbound.origin,
        airplane=outbound.airplane,
        departure_time=outbound.departure_time + timedelta(days=3),
        arrival_time=outbound.departure_time + timedelta(days=3, hours=7),
        base_price=Decimal("300.00"),
        gate="R1",
        status=FlightStatus.SCHEDULED,
    )
    profile = CustomerProfile.objects.get(user=customer)
    profile.balance = Decimal("1000.00")
    profile.save(update_fields=["balance"])

    rt = cust.post(
        "/api/v1/bookings/",
        {
            "flight_id": str(outbound.id),
            "seat_type_id": str(eco.id),
            "return_flight_id": str(ret_flight.id),
            "return_seat_type_id": str(eco.id),
            "contact_email": customer.email,
            "passengers": [{"first_name": "Rt", "last_name": "Pax", "document_number": "RT-P1"}],
        },
        format="json",
    )
    assert rt.status_code == 201
    # Outbound $200 + Return $300 = $500
    assert Decimal(rt.data["total_amount"]) == Decimal("500.00")
    pay = cust.post(
        "/api/v1/payments/charge/",
        {"booking_reference": rt.data["booking_reference"], "payment_method": "BALANCE"},
        format="json",
    )
    assert pay.status_code == 200
    profile.refresh_from_db()
    assert profile.balance == Decimal("500.00")

    # Cancel ONLY outbound leg -> refund $200 (not $500!), return ticket stays PAID & check-in-able
    cancel_flight_and_refund(outbound.id)
    profile.refresh_from_db()
    assert profile.balance == Decimal("700.00")

    booking_obj = Booking.objects.get(booking_reference=rt.data["booking_reference"])
    assert booking_obj.status == BookingStatus.PARTIALLY_CANCELLED
    out_tkt = booking_obj.tickets.get(flight=outbound)
    ret_tkt = booking_obj.tickets.get(flight=ret_flight)
    assert out_tkt.status == TicketStatus.CANCELLED
    assert ret_tkt.status == TicketStatus.PAID
    ci_ret = cust.post(f"/api/v1/cabinet/tickets/{ret_tkt.ticket_code}/check-in/")
    assert ci_ret.status_code == 200

    # 3. Counter check-in preserves expired promo code discount_amount
    exp_promo = Discount.objects.create(
        code="FLASH25",
        discount_type=DiscountType.FIXED,
        value=Decimal("25.00"),
        is_active=True,
    )
    b_promo = cust.post(
        "/api/v1/bookings/",
        {
            "flight_id": str(ret_flight.id),
            "seat_type_id": str(eco.id),
            "discount_code": "FLASH25",
            "contact_email": customer.email,
            "passengers": [{"first_name": "Promo", "last_name": "Freeze", "document_number": "PF1"}],
        },
        format="json",
    )
    assert b_promo.status_code == 201
    assert Decimal(b_promo.data["discount_amount"]) == Decimal("25.00")
    cust.post(
        "/api/v1/payments/charge/",
        {"booking_reference": b_promo.data["booking_reference"], "payment_method": "BALANCE"},
        format="json",
    )
    # Promo expires before airport check-in
    exp_promo.valid_until = timezone.now() - timedelta(hours=1)
    exp_promo.save(update_fields=["valid_until"])
    ci_promo = checkin.post(
        "/api/v1/staff/checkin/",
        {"ticket_code": b_promo.data["tickets"][0]["ticket_code"], "luggage_fee": "30.00"},
        format="json",
    )
    assert ci_promo.status_code == 200
    promo_booking = Booking.objects.get(booking_reference=b_promo.data["booking_reference"])
    assert promo_booking.discount_amount == Decimal("25.00")

    # 4. Expired RESERVED booking refunds redeemed miles back to LoyaltyAccount
    u_miles = User.objects.create_user(
        email="expire.miles@example.com", password="StrongPassword#2026!", role=UserRole.CUSTOMER
    )
    p_miles = CustomerProfile.objects.get(user=u_miles)
    la_miles = LoyaltyAccount.objects.create(
        customer_profile=p_miles, miles_balance=5000, lifetime_miles=5000
    )
    b_exp = auth_client(u_miles).post(
        "/api/v1/bookings/",
        {
            "flight_id": str(ret_flight.id),
            "seat_type_id": str(eco.id),
            "contact_email": u_miles.email,
            "redeem_miles": 2000,
            "passengers": [{"first_name": "Exp", "last_name": "Miles", "document_number": "EM1"}],
        },
        format="json",
    )
    assert b_exp.status_code == 201
    la_miles.refresh_from_db()
    assert la_miles.miles_balance == 3000
    Booking.objects.filter(booking_reference=b_exp.data["booking_reference"]).update(
        created_at=timezone.now() - timedelta(minutes=30)
    )
    exp_res = expire_unpaid_bookings(ttl_minutes=15)
    assert exp_res["miles_refunded"] == 2000
    la_miles.refresh_from_db()
    assert la_miles.miles_balance == 5000
    assert MilesTransaction.objects.filter(
        account=la_miles, tx_type=MilesTransactionType.REFUND, miles=2000
    ).exists()

    # 5. Analytics: no double-subtraction of refunds and unpaid RESERVED excluded
    b_ref = Booking.objects.create(
        user=customer,
        contact_email=customer.email,
        status=BookingStatus.CANCELLED,
        subtotal_amount=Decimal("100.00"),
        total_amount=Decimal("100.00"),
    )
    Payment.objects.create(
        booking=b_ref,
        amount=Decimal("100.00"),
        status=PaymentStatus.REFUNDED,
    )
    stats = compute_supervisor_analytics(days=30)
    gross = Decimal(stats["kpis"]["gross_revenue"])
    refunded = Decimal(stats["kpis"]["refunded_amount"])
    net = Decimal(stats["kpis"]["net_revenue"])
    # $200.00 partial refund from round-trip outbound cancellation + $100.00 full refund = $300.00
    assert refunded == Decimal("300.00")
    assert net == gross - refunded
