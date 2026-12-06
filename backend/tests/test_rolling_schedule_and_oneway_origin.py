from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from django.core.management import call_command
from django.test import override_settings

from apps.fleet.models import Airplane, AirplaneOperationalStatus
from apps.flights.models import Flight, FlightStatus
from apps.flights.schedule import CORE_DAILY_ROUTES, maintain_rolling_flight_schedule
from apps.flights.tasks import maintain_rolling_schedule_task


@pytest.mark.django_db
def test_rolling_schedule_populates_14_days_marks_past_departed_and_is_idempotent():
    call_command("seed_demo_data")

    # Add a past SCHEDULED and a past BOARDING flight, plus a past CANCELLED flight (must stay CANCELLED)
    ref_flight = Flight.objects.filter(status=FlightStatus.SCHEDULED).first()
    assert ref_flight is not None
    now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)

    past_sched = Flight.objects.create(
        flight_number="DA-PAST-SCHED",
        origin=ref_flight.origin,
        destination=ref_flight.destination,
        airplane=ref_flight.airplane,
        departure_time=now - timedelta(hours=3),
        arrival_time=now + timedelta(hours=4),
        base_price=Decimal("300.00"),
        gate="B1",
        status=FlightStatus.SCHEDULED,
    )
    past_boarding = Flight.objects.create(
        flight_number="DA-PAST-BOARD",
        origin=ref_flight.origin,
        destination=ref_flight.destination,
        airplane=ref_flight.airplane,
        departure_time=now - timedelta(minutes=30),
        arrival_time=now + timedelta(hours=6),
        base_price=Decimal("300.00"),
        gate="B2",
        status=FlightStatus.BOARDING,
    )
    past_cancelled = Flight.objects.create(
        flight_number="DA-PAST-CANC",
        origin=ref_flight.origin,
        destination=ref_flight.destination,
        airplane=ref_flight.airplane,
        departure_time=now - timedelta(hours=2),
        arrival_time=now + timedelta(hours=5),
        base_price=Decimal("300.00"),
        gate="B3",
        status=FlightStatus.CANCELLED,
    )

    first_run = maintain_rolling_flight_schedule(horizon_days=14, now=now)
    assert first_run["horizon_days"] == 14
    assert first_run["departed_updated"] >= 2
    assert first_run["created_flights"] > 0
    assert first_run["skipped_grounded"] == 0

    past_sched.refresh_from_db()
    past_boarding.refresh_from_db()
    past_cancelled.refresh_from_db()
    assert past_sched.status == FlightStatus.DEPARTED
    assert past_boarding.status == FlightStatus.DEPARTED
    assert past_cancelled.status == FlightStatus.CANCELLED

    # Verify day +14 exists with date-stamped code and attached active options
    day14_flight = Flight.objects.get(flight_number="DA101-20261224")
    assert day14_flight.status == FlightStatus.SCHEDULED
    assert day14_flight.available_options.count() >= 1

    # Second run at the same timestamp is 100% idempotent
    second_run = maintain_rolling_flight_schedule(horizon_days=14, now=now)
    assert second_run["created_flights"] == 0
    assert second_run["departed_updated"] == 0
    assert second_run["skipped_existing"] == 14 * len(CORE_DAILY_ROUTES)

    # Cancelling a scheduled flight on day +14 must NOT cause the next run to recreate it
    day14_flight.status = FlightStatus.CANCELLED
    day14_flight.save(update_fields=["status"])
    third_run = maintain_rolling_flight_schedule(horizon_days=14, now=now)
    assert third_run["created_flights"] == 0
    assert Flight.objects.filter(flight_number="DA101-20261224").count() == 1


@pytest.mark.django_db
def test_rolling_schedule_deduplicates_legacy_seeded_flights_and_respects_grounded_fleet():
    from django.utils import timezone

    call_command("seed_demo_data")
    now = timezone.now()
    base_day_utc = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)

    # Days 1..5 are already populated by seed_demo_data -> horizon_days=5 creates 0 duplicates
    dedup_res = maintain_rolling_flight_schedule(horizon_days=5, now=now)
    assert dedup_res["created_flights"] == 0
    assert dedup_res["skipped_existing"] == 5 * len(CORE_DAILY_ROUTES)

    # Ground DA-320B (default for DA310 LHR->BER) -> day +6 falls back to an ACTIVE airplane
    Airplane.objects.filter(registration_number="DA-320B").update(
        operational_status=AirplaneOperationalStatus.GROUNDED
    )
    res = maintain_rolling_flight_schedule(horizon_days=6, now=now)
    assert res["created_flights"] == len(CORE_DAILY_ROUTES)
    assert res["skipped_grounded"] == 0
    day6_start = base_day_utc + timedelta(days=6)
    da310 = Flight.objects.filter(
        flight_number__startswith="DA310-",
        departure_time__gte=day6_start,
        departure_time__lt=day6_start + timedelta(days=1),
    ).first()
    assert da310 is not None
    assert da310.airplane.operational_status != AirplaneOperationalStatus.GROUNDED

    # Ground ALL aircraft -> future day +7 routes are skipped cleanly without error
    Airplane.objects.all().update(operational_status=AirplaneOperationalStatus.GROUNDED)
    grounded_res = maintain_rolling_flight_schedule(horizon_days=7, now=now)
    assert grounded_res["skipped_grounded"] == len(CORE_DAILY_ROUTES)
    assert grounded_res["created_flights"] == 0


@pytest.mark.django_db
def test_rolling_schedule_horizon_zero_and_celery_task_and_management_command():
    call_command("seed_demo_data")

    zero_res = maintain_rolling_flight_schedule(horizon_days=0)
    assert zero_res["created_flights"] == 0
    assert zero_res["horizon_days"] == 0

    with override_settings(ROLLING_FLIGHT_SCHEDULE_ENABLED=False):
        disabled = maintain_rolling_schedule_task(horizon_days=3)
    assert disabled["enabled"] is False
    assert disabled["created_flights"] == 0

    with override_settings(ROLLING_FLIGHT_SCHEDULE_ENABLED=True):
        enabled = maintain_rolling_schedule_task(horizon_days=7)
    assert enabled["enabled"] is True
    assert enabled["horizon_days"] == 7

    # Management command runs cleanly
    call_command("maintain_flight_schedule", "--horizon-days", "7")


@pytest.mark.django_db
def test_one_way_flight_search_filters_by_origin_or_any_origin(api_client):
    call_command("seed_demo_data")
    # Find a date that has both JFK->LHR (DA101) and BER->LHR (DA520)
    da101 = Flight.objects.filter(flight_number__startswith="DA101-").first()
    assert da101 is not None
    date_str = da101.departure_time.date().isoformat()

    # Destination-only search (Any origin) returns both JFK->LHR and BER->LHR
    any_origin = api_client.get(f"/api/v1/flights/search/?destination=LHR&date={date_str}&passengers=1")
    assert any_origin.status_code == 200
    origins_found = {f["origin"]["code"] for f in any_origin.data}
    assert {"JFK", "BER"}.issubset(origins_found)

    # Explicit one-way origin filter returns only JFK->LHR
    jfk_only = api_client.get(
        f"/api/v1/flights/search/?origin=JFK&destination=LHR&date={date_str}&passengers=1"
    )
    assert jfk_only.status_code == 200
    assert len(jfk_only.data) >= 1
    assert all(
        f["origin"]["code"] == "JFK" and f["destination"]["code"] == "LHR" for f in jfk_only.data
    )
