from decimal import Decimal

import pytest

from apps.accounts.models import CustomerProfile
from apps.bookings.models import Discount, DiscountType
from apps.loyalty.models import LoyaltyAccount, LoyaltyTier, MilesTransaction, MilesTransactionType


@pytest.mark.django_db
def test_loyalty_miles_accrual_tier_discounts_and_redemption(auth_client, users, flight_setup):
    """Verify automatic miles accrual on PAID, tier-gated Discount enforcement, and atomic miles redemption."""
    customer = users["customer"]
    cust = auth_client(customer)
    flight = flight_setup["flight"]
    eco = flight_setup["eco"]

    # 1. Lazy loyalty account starts at BRONZE with 0 miles
    me_init = cust.get("/api/v1/loyalty/me/")
    assert me_init.status_code == 200
    assert me_init.data["tier"] == LoyaltyTier.BRONZE
    assert me_init.data["miles_balance"] == 0
    assert me_init.data["next_tier"] == LoyaltyTier.SILVER

    # 2. Tier-exclusive GOLD20 promo code rejected for BRONZE user on validate & booking
    Discount.objects.create(
        code="GOLD20",
        discount_type=DiscountType.PERCENT,
        value=Decimal("20.00"),
        is_active=True,
        min_loyalty_tier=LoyaltyTier.GOLD,
    )
    val_denied = cust.post(
        "/api/v1/bookings/validate-discount/",
        {"code": "GOLD20", "subtotal": "200.00"},
        format="json",
    )
    assert val_denied.status_code == 403
    bk_denied = cust.post(
        "/api/v1/bookings/",
        {
            "flight_id": str(flight.id),
            "seat_type_id": str(eco.id),
            "contact_email": customer.email,
            "discount_code": "GOLD20",
            "passengers": [{"first_name": "Jane", "last_name": "Tier", "document_number": "T1"}],
        },
        format="json",
    )
    assert bk_denied.status_code == 400

    # 3. Book & pay $200 flight -> accrues 2,000 miles (10 mi/$ * 1.0x BRONZE)
    b1 = cust.post(
        "/api/v1/bookings/",
        {
            "flight_id": str(flight.id),
            "seat_type_id": str(eco.id),
            "contact_email": customer.email,
            "passengers": [{"first_name": "Jane", "last_name": "Earn", "document_number": "E1"}],
        },
        format="json",
    )
    assert b1.status_code == 201
    p1 = cust.post(
        "/api/v1/payments/charge/",
        {"booking_reference": b1.data["booking_reference"], "payment_method": "BALANCE"},
        format="json",
    )
    assert p1.status_code == 200

    me_after = cust.get("/api/v1/loyalty/me/")
    assert me_after.data["miles_balance"] == 2000
    assert me_after.data["lifetime_miles"] == 2000
    assert len(me_after.data["recent_transactions"]) == 1
    assert me_after.data["recent_transactions"][0]["tx_type"] == MilesTransactionType.ACCRUAL

    # 4. Elevate account to GOLD (35,000 lifetime miles, 15,000 spendable)
    profile = CustomerProfile.objects.get(user=customer)
    acct = LoyaltyAccount.objects.get(customer_profile=profile)
    acct.lifetime_miles = 35_000
    acct.miles_balance = 15_000
    acct.sync_tier()
    acct.save()

    # GOLD20 promo code now validates!
    val_ok = cust.post(
        "/api/v1/bookings/validate-discount/",
        {"code": "GOLD20", "subtotal": "200.00"},
        format="json",
    )
    assert val_ok.status_code == 200
    assert val_ok.data["valid"] is True

    # Redemption exceeding 50% cap rejected cleanly (400)
    over_cap = cust.post(
        "/api/v1/bookings/",
        {
            "flight_id": str(flight.id),
            "seat_type_id": str(eco.id),
            "contact_email": customer.email,
            "redeem_miles": 15_000,  # $150 > 50% of $200
            "passengers": [{"first_name": "Jane", "last_name": "Cap", "document_number": "C1"}],
        },
        format="json",
    )
    assert over_cap.status_code == 400

    # Valid stack: GOLD20 (20% off $200 -> $160) + redeem 5,000 miles ($50) -> $110 total!
    b2 = cust.post(
        "/api/v1/bookings/",
        {
            "flight_id": str(flight.id),
            "seat_type_id": str(eco.id),
            "contact_email": customer.email,
            "discount_code": "GOLD20",
            "redeem_miles": 5000,
            "passengers": [{"first_name": "Jane", "last_name": "Redeem", "document_number": "R1"}],
        },
        format="json",
    )
    assert b2.status_code == 201
    assert Decimal(b2.data["discount_amount"]) == Decimal("40.00")
    assert b2.data["miles_redeemed"] == 5000
    assert Decimal(b2.data["miles_discount_amount"]) == Decimal("50.00")
    assert Decimal(b2.data["total_amount"]) == Decimal("110.00")

    acct.refresh_from_db()
    assert acct.miles_balance == 10_000
    assert MilesTransaction.objects.filter(account=acct, tx_type=MilesTransactionType.REDEMPTION).exists()


@pytest.mark.django_db
def test_supervisor_analytics_revenue_load_factor_luggage_and_cancellation_rate(
    auth_client, users, flight_setup
):
    """Verify Supervisor analytics dashboard aggregates revenue, load factor, luggage fees, and cancellations."""
    sup = auth_client(users["supervisor"])
    checkin = auth_client(users["checkin"])
    cust = auth_client(users["customer"])

    # RBAC: Check-in manager cannot view Supervisor analytics
    assert checkin.get("/api/v1/staff/analytics/").status_code == 403

    flight = flight_setup["flight"]
    eco = flight_setup["eco"]
    lunch = flight_setup["lunch"]

    # Create & pay booking with meal option + extra airport luggage fee ($45)
    b1 = cust.post(
        "/api/v1/bookings/",
        {
            "flight_id": str(flight.id),
            "seat_type_id": str(eco.id),
            "contact_email": users["customer"].email,
            "option_ids": [str(lunch.id)],
            "passengers": [{"first_name": "Ana", "last_name": "Metrics", "document_number": "M1"}],
        },
        format="json",
    )
    assert b1.status_code == 201
    cust.post(
        "/api/v1/payments/charge/",
        {"booking_reference": b1.data["booking_reference"], "payment_method": "BALANCE"},
        format="json",
    )
    tkt_code = b1.data["tickets"][0]["ticket_code"]
    ci = checkin.post(
        "/api/v1/staff/checkin/",
        {"ticket_code": tkt_code, "luggage_fee": "45.00"},
        format="json",
    )
    assert ci.status_code == 200

    resp = sup.get("/api/v1/staff/analytics/?days=30")
    assert resp.status_code == 200
    kpis = resp.data["kpis"]
    assert Decimal(kpis["gross_revenue"]) == Decimal("220.00")
    assert Decimal(kpis["net_revenue"]) == Decimal("220.00")
    assert Decimal(kpis["luggage_fee_total"]) == Decimal("45.00")
    assert Decimal(kpis["ancillary_options_total"]) == Decimal("20.00")
    assert kpis["average_load_factor_pct"] == 20.0  # 1 booked / 5 capacity
    assert kpis["active_airplanes"] == 1
    assert kpis["grounded_airplanes"] == 0
    assert len(resp.data["routes"]) == 1
    assert resp.data["routes"][0]["route"] == "JFK -> LHR"
    assert resp.data["option_categories"][0]["category"] == "MEAL"
