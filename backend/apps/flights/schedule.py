import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from django.conf import settings
from django.db import connection, transaction
from django.utils import timezone

from apps.fleet.models import Airplane, AirplaneOperationalStatus, Airport
from apps.flights.models import Flight, FlightStatus, Option

logger = logging.getLogger("djangoair.flights.schedule")

DEFAULT_ROLLING_HORIZON_DAYS = 14
_ROLLING_SCHEDULE_LOCK_KEY = 4815162342

# Core daily route network shared by initial demo seeding and rolling schedule maintenance:
# (flight_prefix, origin_code, destination_code, default_aircraft_reg, duration_hours, base_price, gate)
CORE_DAILY_ROUTES: tuple[tuple[str, str, str, str, int, Decimal, str], ...] = (
    ("DA101", "JFK", "LHR", "DA-787C", 7, Decimal("420.00"), "B12"),
    ("DA102", "LHR", "JFK", "DA-787C", 7, Decimal("430.00"), "B14"),
    ("DA204", "JFK", "CDG", "DA-787C", 7, Decimal("440.00"), "A4"),
    ("DA205", "CDG", "JFK", "DA-787C", 7, Decimal("445.00"), "A6"),
    ("DA310", "LHR", "BER", "DA-320B", 2, Decimal("150.00"), "C8"),
    ("DA415", "CDG", "DXB", "DA-787C", 6, Decimal("510.00"), "D2"),
    ("DA520", "BER", "LHR", "DA-737A", 2, Decimal("145.00"), "A9"),
    ("DA630", "DXB", "NRT", "DA-787C", 9, Decimal("680.00"), "E1"),
)


def _select_airworthy_plane(
    default_reg: str,
    planes_by_reg: dict[str, Airplane],
    fallback_planes: list[Airplane],
) -> Airplane | None:
    preferred = planes_by_reg.get(default_reg)
    if preferred is not None and preferred.operational_status == AirplaneOperationalStatus.ACTIVE:
        return preferred
    for candidate in fallback_planes:
        if candidate.operational_status == AirplaneOperationalStatus.ACTIVE:
            return candidate
    if preferred is not None and preferred.operational_status != AirplaneOperationalStatus.GROUNDED:
        return preferred
    for candidate in fallback_planes:
        if candidate.operational_status != AirplaneOperationalStatus.GROUNDED:
            return candidate
    return None


@transaction.atomic
def maintain_rolling_flight_schedule(
    *,
    horizon_days: int | None = None,
    now: datetime | None = None,
) -> dict[str, int]:
    """Transition past flights to DEPARTED and idempotently populate daily routes across the rolling horizon.

    Acquires a PostgreSQL transaction-scoped advisory lock so concurrent Beat/CLI runs never
    create duplicate flights, and deduplicates per route + UTC calendar day (including legacy
    `DA101-1`..`DA630-5` flights and Supervisor-cancelled flights).
    """
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [_ROLLING_SCHEDULE_LOCK_KEY])

    current_time = now if now is not None else timezone.now()
    effective_horizon = (
        int(horizon_days)
        if horizon_days is not None
        else int(getattr(settings, "ROLLING_FLIGHT_HORIZON_DAYS", DEFAULT_ROLLING_HORIZON_DAYS))
    )
    effective_horizon = max(effective_horizon, 0)

    # 1. Mark past scheduled/boarding flights as DEPARTED
    departed_updated = Flight.objects.filter(
        status__in=[FlightStatus.SCHEDULED, FlightStatus.BOARDING],
        departure_time__lt=current_time,
    ).update(status=FlightStatus.DEPARTED)

    if effective_horizon == 0:
        return {
            "departed_updated": departed_updated,
            "created_flights": 0,
            "skipped_existing": 0,
            "skipped_grounded": 0,
            "horizon_days": 0,
        }

    # 2. Load fleet & options; if airports/airplanes have not been provisioned, exit cleanly
    airports_by_code = {ap.code: ap for ap in Airport.objects.all()}
    planes_list = list(Airplane.objects.all())
    planes_by_reg = {p.registration_number: p for p in planes_list}
    fallback_planes = [
        p for p in planes_list if p.operational_status != AirplaneOperationalStatus.GROUNDED
    ]
    active_options = list(Option.objects.filter(is_active=True))

    created_flights = 0
    skipped_existing = 0
    skipped_grounded = 0

    base_day_utc = current_time.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)

    # Preload existing flights in the horizon window to avoid N+1 existence checks
    window_start = base_day_utc + timedelta(days=1)
    window_end = base_day_utc + timedelta(days=effective_horizon + 1)
    existing_flights = Flight.objects.filter(
        departure_time__gte=window_start,
        departure_time__lt=window_end,
    ).values_list("flight_number", "origin__code", "destination__code", "departure_time")

    existing_route_days: set[tuple[str, str, str, str]] = set()
    existing_numbers: set[str] = set()
    for fnum_existing, orig_c, dest_c, dep_dt in existing_flights:
        existing_numbers.add(fnum_existing)
        prefix = fnum_existing.split("-", 1)[0]
        day_key = dep_dt.astimezone(UTC).strftime("%Y%m%d")
        existing_route_days.add((prefix, orig_c, dest_c, day_key))

    for day_offset in range(1, effective_horizon + 1):
        day_start = base_day_utc + timedelta(days=day_offset)
        day_stamp = day_start.strftime("%Y%m%d")

        for idx, (fnum, orig_code, dest_code, reg, dur_h, price, gate) in enumerate(CORE_DAILY_ROUTES):
            orig_ap = airports_by_code.get(orig_code)
            dest_ap = airports_by_code.get(dest_code)
            if orig_ap is None or dest_ap is None:
                continue

            flight_code = f"{fnum}-{day_stamp}"
            route_day_key = (fnum, orig_code, dest_code, day_stamp)
            if route_day_key in existing_route_days or flight_code in existing_numbers:
                skipped_existing += 1
                continue

            plane = _select_airworthy_plane(reg, planes_by_reg, fallback_planes)
            if plane is None:
                skipped_grounded += 1
                continue

            dep = day_start + timedelta(hours=6 + (idx * 2))
            arr = dep + timedelta(hours=dur_h)
            flight = Flight.objects.create(
                flight_number=flight_code,
                origin=orig_ap,
                destination=dest_ap,
                airplane=plane,
                departure_time=dep,
                arrival_time=arr,
                base_price=price,
                gate=gate,
                status=FlightStatus.SCHEDULED,
            )
            if active_options:
                flight.available_options.set(active_options)
            existing_route_days.add(route_day_key)
            existing_numbers.add(flight_code)
            created_flights += 1

    result = {
        "departed_updated": departed_updated,
        "created_flights": created_flights,
        "skipped_existing": skipped_existing,
        "skipped_grounded": skipped_grounded,
        "horizon_days": effective_horizon,
    }
    logger.info("Rolling flight schedule maintenance complete: %s", result)
    return result
