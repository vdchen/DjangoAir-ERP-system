"""Real PostgreSQL 16 + Real Redis 7 concurrency, lock-ordering, non-eager Celery, and constraint tests."""

from __future__ import annotations

import os
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.db import IntegrityError, connection, connections, transaction
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import CustomerProfile, User, UserRole
from apps.bookings.models import Booking, BookingStatus, Passenger, Ticket, TicketStatus
from apps.bookings.services import create_booking, online_check_in
from apps.fleet.models import Airplane, AirplaneSeatConfig, Airport, SeatType
from apps.flights.models import Flight, FlightStatus
from apps.flights.seat_map import hold_seats, release_seats
from apps.integrations.events import publish_domain_event
from apps.integrations.exceptions import DomainValidationError
from apps.integrations.models import OutboxEvent, OutboxStatus
from apps.integrations.tasks import relay_outbox_event, retry_failed_outbox_events
from apps.loyalty.models import LoyaltyAccount
from apps.maintenance.models import MaintenanceCheckType, MaintenanceSeverity, MaintenanceStatus
from apps.maintenance.services import complete_maintenance_log, create_maintenance_log
from apps.payments.models import Payment, PaymentStatus
from apps.payments.services import finalize_paid_booking

requires_postgres = pytest.mark.skipif(
    connection.vendor != "postgresql",
    reason="Real PostgreSQL row-level locking / CheckConstraint test requires PostgreSQL 16.",
)
requires_redis = pytest.mark.skipif(
    os.environ.get("USE_REDIS_FOR_TESTS", "0") != "1",
    reason="Real Redis integration test requires USE_REDIS_FOR_TESTS=1.",
)


def _make_fleet_and_opposite_flights():
    jfk = Airport.objects.create(code="JFK", name="JFK Intl", city="New York", country="USA")
    lhr = Airport.objects.create(code="LHR", name="Heathrow", city="London", country="UK")
    eco = SeatType.objects.create(code="ECO", name="Economy", price_multiplier=Decimal("1.00"))
    plane1 = Airplane.objects.create(
        registration_number=f"PG-{uuid.uuid4().hex[:6]}",
        model_name="Boeing 737",
        total_capacity=20,
    )
    plane2 = Airplane.objects.create(
        registration_number=f"PG-{uuid.uuid4().hex[:6]}",
        model_name="Airbus A320",
        total_capacity=20,
    )
    AirplaneSeatConfig.objects.create(airplane=plane1, seat_type=eco, seat_count=20)
    AirplaneSeatConfig.objects.create(airplane=plane2, seat_type=eco, seat_count=20)

    dep = timezone.now() + timedelta(days=2)
    f_out = Flight.objects.create(
        flight_number=f"DA{uuid.uuid4().hex[:4].upper()}",
        origin=jfk,
        destination=lhr,
        airplane=plane1,
        departure_time=dep,
        arrival_time=dep + timedelta(hours=7),
        base_price=Decimal("200.00"),
        status=FlightStatus.SCHEDULED,
    )
    f_ret = Flight.objects.create(
        flight_number=f"DA{uuid.uuid4().hex[:4].upper()}",
        origin=lhr,
        destination=jfk,
        airplane=plane2,
        departure_time=dep + timedelta(days=1),
        arrival_time=dep + timedelta(days=1, hours=7),
        base_price=Decimal("210.00"),
        status=FlightStatus.SCHEDULED,
    )
    return jfk, lhr, eco, plane1, plane2, f_out, f_ret


@requires_postgres
@pytest.mark.django_db(transaction=True)
def test_pg_parallel_opposite_route_bookings_zero_deadlocks():
    """Opposite-route JFK->LHR and LHR->JFK concurrent bookings must NEVER deadlock on Airport/SeatType."""
    _jfk, _lhr, eco, _p1, _p2, f_out, f_ret = _make_fleet_and_opposite_flights()
    barrier = threading.Barrier(6)
    errors: list[Exception] = []

    def worker(idx: int) -> str:
        try:
            flight_id = f_out.id if idx % 2 == 0 else f_ret.id
            barrier.wait(timeout=10)
            booking = create_booking(
                flight_id=flight_id,
                seat_type_id=eco.id,
                contact_email=f"opp.{idx}.{uuid.uuid4().hex[:6]}@example.com",
                passengers_data=[
                    {
                        "first_name": f"Pax{idx}",
                        "last_name": "Parallel",
                        "document_number": f"DOC{idx:04d}",
                    }
                ],
                option_ids=[],
            )
            return booking.booking_reference
        except Exception as exc:  # pragma: no cover - surfaced via assertion below
            errors.append(exc)
            raise
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=6) as pool:
        refs = list(pool.map(worker, range(6)))

    assert not errors, f"Unexpected concurrency/deadlock errors: {errors}"
    assert len(set(refs)) == 6
    assert Booking.objects.filter(booking_reference__in=refs).count() == 6


@requires_postgres
@pytest.mark.django_db(transaction=True)
def test_pg_parallel_capacity_race_and_concurrent_checkin_unique_seats():
    """6 concurrent bookings for a 4-seat cabin must sell exactly 4 seats with 0 oversells & unique seats."""
    jfk = Airport.objects.create(code="CDG", name="Charles de Gaulle", city="Paris", country="France")
    lhr = Airport.objects.create(code="AMS", name="Schiphol", city="Amsterdam", country="Netherlands")
    eco = SeatType.objects.create(code="ECO", name="Economy", price_multiplier=Decimal("1.00"))
    plane = Airplane.objects.create(
        registration_number=f"CAP-{uuid.uuid4().hex[:6]}",
        model_name="Embraer E190",
        total_capacity=4,
    )
    AirplaneSeatConfig.objects.create(airplane=plane, seat_type=eco, seat_count=4)
    dep = timezone.now() + timedelta(days=1)
    flight = Flight.objects.create(
        flight_number=f"DA{uuid.uuid4().hex[:4].upper()}",
        origin=jfk,
        destination=lhr,
        airplane=plane,
        departure_time=dep,
        arrival_time=dep + timedelta(hours=2),
        base_price=Decimal("120.00"),
        status=FlightStatus.SCHEDULED,
    )

    barrier = threading.Barrier(6)

    def book_worker(idx: int) -> tuple[str, str | None]:
        try:
            barrier.wait(timeout=10)
            booking = create_booking(
                flight_id=flight.id,
                seat_type_id=eco.id,
                contact_email=f"cap.{idx}.{uuid.uuid4().hex[:6]}@example.com",
                passengers_data=[
                    {
                        "first_name": f"Cap{idx}",
                        "last_name": "Racer",
                        "document_number": f"CAP{idx:04d}",
                    }
                ],
                option_ids=[],
            )
            return ("ok", booking.booking_reference)
        except DomainValidationError:
            return ("sold_out", None)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=6) as pool:
        outcomes = list(pool.map(book_worker, range(6)))

    succeeded = [ref for status, ref in outcomes if status == "ok" and ref]
    sold_out = [status for status, _ in outcomes if status == "sold_out"]
    assert len(succeeded) == 4
    assert len(sold_out) == 2

    # Mark all 4 bookings PAID and race concurrent online_check_in calls on the same flight
    Booking.objects.filter(booking_reference__in=succeeded).update(status=BookingStatus.PAID)
    tickets = list(
        Ticket.objects.select_related("booking__user")
        .filter(flight=flight)
        .order_by("id")
    )
    Ticket.objects.filter(flight=flight).update(status=TicketStatus.PAID)
    ci_barrier = threading.Barrier(len(tickets))

    def checkin_worker(tkt: Ticket) -> str:
        try:
            ci_barrier.wait(timeout=10)
            checked = online_check_in(ticket_code=tkt.ticket_code, user=tkt.booking.user)
            return checked.seat_number
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=len(tickets)) as pool:
        assigned_seats = list(pool.map(checkin_worker, tickets))

    assert len(assigned_seats) == 4
    assert len(set(assigned_seats)) == 4


@requires_postgres
@pytest.mark.django_db(transaction=True)
def test_pg_parallel_maintenance_create_and_complete_zero_deadlocks():
    """Canonical Airplane -> MaintenanceLog lock ordering prevents deadlocks under parallel ops."""
    supervisor = User.objects.create_user(
        email=f"sup.{uuid.uuid4().hex[:6]}@test.local",
        password="Password123!",
        role=UserRole.SUPERVISOR,
    )
    plane = Airplane.objects.create(
        registration_number=f"MNT-{uuid.uuid4().hex[:6]}",
        model_name="Airbus A350",
        total_capacity=200,
    )
    initial_logs = [
        create_maintenance_log(
            airplane_id=plane.id,
            check_type=MaintenanceCheckType.A_CHECK,
            severity=MaintenanceSeverity.MAJOR,
            log_status=MaintenanceStatus.IN_PROGRESS,
            description=f"Initial check {i}",
            actor=supervisor,
        )
        for i in range(3)
    ]

    barrier = threading.Barrier(6)
    errors: list[Exception] = []

    def worker(idx: int) -> None:
        try:
            barrier.wait(timeout=10)
            if idx < 3:
                complete_maintenance_log(log_id=initial_logs[idx].id)
            else:
                create_maintenance_log(
                    airplane_id=plane.id,
                    check_type=MaintenanceCheckType.B_CHECK,
                    severity=MaintenanceSeverity.ROUTINE,
                    log_status=MaintenanceStatus.IN_PROGRESS,
                    description=f"Concurrent check {idx}",
                    actor=supervisor,
                )
        except Exception as exc:  # pragma: no cover - surfaced below
            errors.append(exc)
            raise
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(worker, range(6)))

    assert not errors, f"Maintenance lock ordering deadlocked: {errors}"


@requires_postgres
@pytest.mark.django_db(transaction=True)
def test_pg_idempotency_key_10_parallel_requests_creates_single_booking():
    """10 concurrent POST /api/v1/bookings/ with the same Idempotency-Key must create EXACTLY 1 booking."""
    _jfk, _lhr, eco, _p1, _p2, f_out, _f_ret = _make_fleet_and_opposite_flights()
    user = User.objects.create_user(
        email=f"idem.{uuid.uuid4().hex[:6]}@example.com",
        password="Password123!",
    )
    idem_key = f"pg-race-{uuid.uuid4().hex}"
    barrier = threading.Barrier(10)

    def send_booking(_idx: int) -> tuple[int, str | None]:
        try:
            client = APIClient()
            client.force_authenticate(user=user)
            barrier.wait(timeout=10)
            resp = client.post(
                "/api/v1/bookings/",
                {
                    "flight_id": str(f_out.id),
                    "seat_type_id": str(eco.id),
                    "contact_email": user.email,
                    "passengers": [
                        {
                            "first_name": "Idem",
                            "last_name": "Racer",
                            "document_number": "IDEM001",
                        }
                    ],
                },
                format="json",
                HTTP_IDEMPOTENCY_KEY=idem_key,
            )
            ref = resp.data.get("booking_reference") if isinstance(resp.data, dict) else None
            return (resp.status_code, ref)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(send_booking, range(10)))

    status_codes = [code for code, _ in results]
    refs = {ref for code, ref in results if code == 201 and ref}
    # All responses must be either 201 (creator or replay) or 409 (concurrent in-flight lock)
    assert set(status_codes).issubset({201, 409}), f"Unexpected statuses: {status_codes}"
    assert 201 in status_codes
    assert len(refs) == 1
    assert Booking.objects.filter(user=user).count() == 1


@requires_postgres
@pytest.mark.django_db(transaction=True)
def test_pg_outbox_parallel_skip_locked_and_orphan_recovery():
    """Concurrent outbox workers with skip_locked deliver once, and stale attempts=0 orphans recover."""
    stale_orphan = OutboxEvent.objects.create(
        event_type="booking.confirmed",
        payload={"booking_reference": "ORPHAN01"},
        status=OutboxStatus.PENDING,
        attempts=0,
        next_retry_at=None,
    )
    OutboxEvent.objects.filter(pk=stale_orphan.pk).update(
        created_at=timezone.now() - timedelta(minutes=5)
    )

    relay_target = OutboxEvent.objects.create(
        event_type="booking.confirmed",
        payload={"booking_reference": "RACE001"},
        status=OutboxStatus.PENDING,
        attempts=0,
    )

    with patch(
        "apps.integrations.tasks.dispatch_webhook_event",
        return_value={"event": "booking.confirmed", "delivered": 0, "failed": 0, "skipped": 0},
    ) as mock_dispatch:
        barrier = threading.Barrier(4)

        def relay_worker(_idx: int) -> dict:
            try:
                barrier.wait(timeout=10)
                return relay_outbox_event(str(relay_target.id))
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=4) as pool:
            relay_results = list(pool.map(relay_worker, range(4)))

        published_count = sum(1 for r in relay_results if r.get("status") == "published")
        assert published_count == 1
        assert mock_dispatch.call_count == 1

        # Verify retry_failed_outbox_events recovers the orphaned attempts=0 row older than 60s
        with (
            override_settings(CELERY_TASK_ALWAYS_EAGER=False),
            patch("apps.integrations.tasks.relay_outbox_event.delay") as mock_delay,
        ):
            summary = retry_failed_outbox_events(batch_size=20)
        assert summary["retried"] >= 1
        queued_ids = [call.args[0] for call in mock_delay.call_args_list]
        assert str(stale_orphan.id) in queued_ids


@pytest.mark.django_db(transaction=True)
def test_non_eager_celery_rollback_skips_on_commit_tasks():
    """When CELERY_TASK_ALWAYS_EAGER=False, rolled-back transactions must NOT enqueue Celery tasks."""
    _jfk, _lhr, eco, _p1, _p2, f_out, _f_ret = _make_fleet_and_opposite_flights()
    user = User.objects.create_user(
        email=f"rollback.{uuid.uuid4().hex[:6]}@example.com",
        password="Password123!",
    )
    booking = Booking.objects.create(
        user=user,
        contact_email=user.email,
        status=BookingStatus.RESERVED,
        total_amount=Decimal("200.00"),
    )
    pax = Passenger.objects.create(first_name="Roll", last_name="Back", document_number="RB001")
    Ticket.objects.create(
        booking=booking,
        flight=f_out,
        passenger=pax,
        seat_type=eco,
        seat_number="4A",
        base_fare=Decimal("200.00"),
        status=TicketStatus.RESERVED,
    )
    payment = Payment.objects.create(
        booking=booking,
        user=user,
        transaction_id=f"RB-{uuid.uuid4().hex[:8]}",
        provider="emulated",
        amount=Decimal("200.00"),
        status=PaymentStatus.SUCCEEDED,
    )

    with (
        override_settings(CELERY_TASK_ALWAYS_EAGER=False),
        patch("apps.payments.services.send_booking_confirmation_email.delay") as mock_email,
        patch("apps.integrations.tasks.relay_outbox_event.delay") as mock_relay,
    ):
        with pytest.raises(RuntimeError, match="forced_rollback"):
            with transaction.atomic():
                finalize_paid_booking(booking, payment)
                publish_domain_event("booking.test_rollback", {"booking_reference": booking.booking_reference})
                raise RuntimeError("forced_rollback")

        assert mock_email.call_count == 0
        assert mock_relay.call_count == 0

        # Now commit cleanly -> both on_commit Celery tasks MUST enqueue!
        with transaction.atomic():
            finalize_paid_booking(booking, payment)

        assert mock_email.call_count == 1
        assert mock_relay.call_count >= 2


@requires_redis
@pytest.mark.django_db
def test_real_redis_health_ready_cache_and_lua_seat_holds(api_client, flight_setup):
    """Exercise REAL Redis 7 (no mocks): /health/ready/, Django cache, and atomic Lua seat holds."""
    # 1. Readiness endpoint pings real PostgreSQL + real Redis
    ready = api_client.get("/api/v1/health/ready/")
    assert ready.status_code == 200
    ready_payload = ready.json()
    assert ready_payload["status"] == "ok"
    assert ready_payload["database"] is True
    assert ready_payload["redis"] is True

    # 2. Real Redis Django cache round-trip
    cache_key = f"djangoair:verify:{uuid.uuid4().hex}"
    cache.set(cache_key, {"ok": True}, timeout=30)
    assert cache.get(cache_key) == {"ok": True}
    cache.delete(cache_key)

    # 3. Atomic Lua seat hold & ownership-verified release
    flight = flight_setup["flight"]
    held = hold_seats(flight=flight, seat_numbers=["1A"], ttl_seconds=120)
    assert held["held_seats"] == ["1A"]
    owner_token = held["hold_token"]

    # Attacker with wrong token CANNOT release owner's seat hold via Lua script
    attacker_release = release_seats(
        flight_id=str(flight.id),
        seat_numbers=["1A"],
        hold_token="wrong-token-attacker",
    )
    assert attacker_release["released_seats"] == []

    # Legitimate owner token releases cleanly
    owner_release = release_seats(
        flight_id=str(flight.id),
        seat_numbers=["1A"],
        hold_token=owner_token,
    )
    assert owner_release["released_seats"] == ["1A"]


@requires_postgres
@pytest.mark.django_db
def test_pg_db_check_constraints_enforced(users, flight_setup):
    """Verify PostgreSQL enforces non-negative balance/miles, arrival > departure, and non-negative Payment."""
    profile, _ = CustomerProfile.objects.get_or_create(user=users["customer"])
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            CustomerProfile.objects.filter(pk=profile.pk).update(balance=Decimal("-1.00"))

    loyalty, _ = LoyaltyAccount.objects.get_or_create(customer_profile=profile)
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            LoyaltyAccount.objects.filter(pk=loyalty.pk).update(miles_balance=-10)

    flight = flight_setup["flight"]
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            Flight.objects.filter(pk=flight.pk).update(arrival_time=flight.departure_time)

    with pytest.raises(IntegrityError):
        with transaction.atomic():
            Payment.objects.create(
                user=users["customer"],
                transaction_id=f"NEG-{uuid.uuid4().hex[:8]}",
                provider="emulated",
                amount=Decimal("-0.01"),
                status=PaymentStatus.PENDING,
            )


@requires_postgres
@pytest.mark.django_db(transaction=True)
def test_pg_disrupted_ticket_concurrent_rebook_vs_refund_mutually_exclusive():
    """4 concurrent threads racing Copilot confirm vs claim-refund on one DISRUPTED ticket -> EXACTLY 1 wins."""
    from apps.bookings.services import claim_disrupted_ticket_refund
    from apps.copilot.agent import CopilotActionError, confirm_rebooking_proposal
    from apps.copilot.models import ProposalStatus, RebookingProposal
    from apps.flights.services import cancel_flight_and_refund
    from apps.integrations.exceptions import DomainError

    _jfk, _lhr, eco, _p1, p2, f_out, _f_ret = _make_fleet_and_opposite_flights()
    alt_dep = f_out.departure_time + timedelta(hours=6)
    alt_flight = Flight.objects.create(
        flight_number=f"DA{uuid.uuid4().hex[:4].upper()}",
        origin=f_out.origin,
        destination=f_out.destination,
        airplane=p2,
        departure_time=alt_dep,
        arrival_time=alt_dep + timedelta(hours=7),
        base_price=Decimal("260.00"),
        status=FlightStatus.SCHEDULED,
    )
    user = User.objects.create_user(
        email=f"race.disrupt.{uuid.uuid4().hex[:6]}@example.com",
        password="Password123!",
    )
    CustomerProfile.objects.filter(user=user).update(balance=Decimal("0.00"))
    booking = create_booking(
        flight_id=f_out.id,
        seat_type_id=eco.id,
        contact_email=user.email,
        passengers_data=[
            {"first_name": "Disrupt", "last_name": "Racer", "document_number": "DR001"}
        ],
        authenticated_user=user,
    )
    pay = Payment.objects.create(
        booking=booking,
        user=user,
        transaction_id=f"TXN-{uuid.uuid4().hex[:8]}",
        provider="emulated_gateway",
        amount=booking.total_amount,
        status=PaymentStatus.SUCCEEDED,
    )
    finalize_paid_booking(booking, pay)
    cancel_flight_and_refund(f_out.id, resolution_mode="PASSENGER_CHOICE")

    orig_ticket = booking.tickets.get()
    prop1 = RebookingProposal.objects.create(
        user=user,
        original_ticket=orig_ticket,
        proposed_flight=alt_flight,
        proposed_seat_type=eco,
        fee_waived=True,
        fare_difference=Decimal("0.00"),
    )
    prop2 = RebookingProposal.objects.create(
        user=user,
        original_ticket=orig_ticket,
        proposed_flight=alt_flight,
        proposed_seat_type=eco,
        fee_waived=True,
        fare_difference=Decimal("0.00"),
    )

    barrier = threading.Barrier(4)

    def race_worker(idx: int) -> str:
        try:
            barrier.wait(timeout=10)
            if idx == 0:
                confirm_rebooking_proposal(proposal_id=prop1.id, actor=user)
                return "rebooked"
            if idx == 1:
                confirm_rebooking_proposal(proposal_id=prop2.id, actor=user)
                return "rebooked"
            claim_disrupted_ticket_refund(ticket_code=orig_ticket.ticket_code, actor=user)
            return "refunded"
        except (CopilotActionError, DomainError, DomainValidationError):
            return "rejected"
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=4) as pool:
        outcomes = list(pool.map(race_worker, range(4)))

    winners = [o for o in outcomes if o in ("rebooked", "refunded")]
    assert len(winners) == 1, f"Expected exactly 1 winner, got {outcomes}"
    if winners[0] == "rebooked":
        assert RebookingProposal.objects.filter(
            original_ticket=orig_ticket, status=ProposalStatus.CONFIRMED
        ).count() == 1
        assert CustomerProfile.objects.get(user=user).balance == Decimal("0.00")
    else:
        assert RebookingProposal.objects.filter(
            original_ticket=orig_ticket, status=ProposalStatus.CONFIRMED
        ).count() == 0
        assert CustomerProfile.objects.get(user=user).balance == Decimal("200.00")


@requires_postgres
@pytest.mark.django_db(transaction=True)
def test_pg_concurrent_balance_debit_never_overdraws():
    """5 concurrent threads debiting $150 from a $200 balance -> EXACTLY 1 succeeds, balance == $50."""
    user = User.objects.create_user(
        email=f"bal.race.{uuid.uuid4().hex[:6]}@example.com",
        password="Password123!",
    )
    CustomerProfile.objects.filter(user=user).update(balance=Decimal("200.00"))
    barrier = threading.Barrier(5)

    def debit_worker(_idx: int) -> str:
        try:
            profile = CustomerProfile.objects.get(user=user)
            barrier.wait(timeout=10)
            profile.debit(Decimal("150.00"))
            return "ok"
        except ValueError:
            return "insufficient"
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=5) as pool:
        outcomes = list(pool.map(debit_worker, range(5)))

    assert outcomes.count("ok") == 1
    assert outcomes.count("insufficient") == 4
    assert CustomerProfile.objects.get(user=user).balance == Decimal("50.00")


@requires_postgres
@pytest.mark.django_db(transaction=True)
def test_pg_concurrent_loyalty_miles_redemption_never_overdraws():
    """5 concurrent bookings each redeeming 4,000 miles from a 5,000-mile account -> EXACTLY 1 succeeds."""
    _jfk, _lhr, eco, _p1, _p2, f_out, _f_ret = _make_fleet_and_opposite_flights()
    user = User.objects.create_user(
        email=f"miles.race.{uuid.uuid4().hex[:6]}@example.com",
        password="Password123!",
    )
    profile = CustomerProfile.objects.get(user=user)
    acct, _ = LoyaltyAccount.objects.get_or_create(customer_profile=profile)
    acct.miles_balance = 5000
    acct.save(update_fields=["miles_balance"])

    barrier = threading.Barrier(5)

    def redeem_worker(idx: int) -> str:
        try:
            barrier.wait(timeout=10)
            create_booking(
                flight_id=f_out.id,
                seat_type_id=eco.id,
                contact_email=user.email,
                passengers_data=[
                    {"first_name": f"M{idx}", "last_name": "Racer", "document_number": f"MR{idx}"}
                ],
                authenticated_user=user,
                redeem_miles=4000,
            )
            return "ok"
        except DomainValidationError:
            return "insufficient"
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=5) as pool:
        outcomes = list(pool.map(redeem_worker, range(5)))

    assert outcomes.count("ok") == 1
    assert outcomes.count("insufficient") == 4
    acct.refresh_from_db()
    assert acct.miles_balance == 1000


@requires_postgres
@pytest.mark.django_db(transaction=True)
def test_pg_concurrent_roundtrip_booking_and_flight_cancel_deadlock_free():
    """Parallel round-trip create_booking + cancel_flight_and_refund must complete with 0 deadlocks."""
    from apps.flights.services import cancel_flight_and_refund

    _jfk, _lhr, eco, _p1, _p2, f_out, f_ret = _make_fleet_and_opposite_flights()
    barrier = threading.Barrier(5)
    unexpected_errors: list[Exception] = []

    def worker(idx: int) -> str:
        try:
            barrier.wait(timeout=10)
            if idx == 0:
                cancel_flight_and_refund(f_out.id)
                return "cancelled"
            create_booking(
                flight_id=f_out.id,
                seat_type_id=eco.id,
                return_flight_id=f_ret.id,
                return_seat_type_id=eco.id,
                contact_email=f"rt.race.{idx}.{uuid.uuid4().hex[:6]}@example.com",
                passengers_data=[
                    {"first_name": f"RT{idx}", "last_name": "Race", "document_number": f"RTR{idx}"}
                ],
            )
            return "booked"
        except DomainValidationError:
            return "rejected_cancelled"
        except Exception as exc:  # pragma: no cover - surfaced below
            unexpected_errors.append(exc)
            raise
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=5) as pool:
        outcomes = list(pool.map(worker, range(5)))

    assert not unexpected_errors, f"Deadlock or unexpected concurrency error: {unexpected_errors}"
    assert "cancelled" in outcomes
    f_out.refresh_from_db()
    assert f_out.status == FlightStatus.CANCELLED


@pytest.mark.django_db(transaction=True)
def test_non_eager_celery_rollback_skips_cancel_email_and_stripe_refund():
    """Rolled-back cancel_flight_and_refund MUST NOT enqueue cancellation email OR Stripe refund tasks."""
    from apps.flights.services import cancel_flight_and_refund

    _jfk, _lhr, eco, _p1, _p2, f_out, _f_ret = _make_fleet_and_opposite_flights()
    user = User.objects.create_user(
        email=f"cancel.rb.{uuid.uuid4().hex[:6]}@example.com",
        password="Password123!",
    )
    booking = create_booking(
        flight_id=f_out.id,
        seat_type_id=eco.id,
        contact_email=user.email,
        passengers_data=[
            {"first_name": "Cancel", "last_name": "Rollback", "document_number": "CRB1"}
        ],
        authenticated_user=user,
    )
    pay = Payment.objects.create(
        booking=booking,
        user=user,
        transaction_id=f"pi_rb_{uuid.uuid4().hex[:8]}",
        provider="stripe",
        amount=booking.total_amount,
        status=PaymentStatus.SUCCEEDED,
    )
    finalize_paid_booking(booking, pay)

    with (
        override_settings(CELERY_TASK_ALWAYS_EAGER=False),
        patch("apps.flights.services.send_flight_cancellation_email.delay") as mock_cancel_email,
        patch("apps.payments.tasks.execute_stripe_refund.delay") as mock_stripe_rfd,
    ):
        with pytest.raises(RuntimeError, match="forced_cancel_rollback"):
            with transaction.atomic():
                cancel_flight_and_refund(f_out.id)
                raise RuntimeError("forced_cancel_rollback")

        assert mock_cancel_email.call_count == 0
        assert mock_stripe_rfd.call_count == 0

        # Commit cleanly -> both tasks enqueue strictly after commit!
        cancel_flight_and_refund(f_out.id)
        assert mock_cancel_email.call_count == 1
        assert mock_stripe_rfd.call_count == 1
