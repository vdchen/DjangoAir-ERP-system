import secrets
from dataclasses import dataclass
from decimal import Decimal

from django.core.cache import cache

from apps.flights.models import Flight, FlightStatus

DEFAULT_SEAT_HOLD_TTL_SECONDS = 600  # 10 minutes
MIN_SEAT_HOLD_TTL_SECONDS = 30
MAX_SEAT_HOLD_TTL_SECONDS = 600  # Server-enforced ceiling against inventory DoS (M-2)
MAX_SEATS_PER_HOLD = 6
MAX_ACTIVE_HOLDS_PER_CLIENT_FLIGHT = 12
SEAT_HOLD_KEY_PREFIX = "djangoair:seat_hold"
SEAT_HOLD_CLIENT_PREFIX = "djangoair:seat_hold_client"

_RELEASE_LUA_SCRIPT = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
else
    return 0
end
"""


class SeatHoldConflictError(Exception):
    """Raised when a requested seat is occupied, invalid, or held by another session."""


class SeatHoldValidationError(Exception):
    """Raised when seat hold parameters violate validation/DoS caps (HTTP 400)."""


@dataclass
class CabinLayout:
    seats: list[dict]
    seat_lookup: dict[str, dict]
    rows: list[dict]


def _hold_cache_key(flight_id: str, seat_number: str) -> str:
    return f"{SEAT_HOLD_KEY_PREFIX}:{flight_id}:{seat_number.upper()}"


def _client_hold_key(flight_id: str, client_key: str) -> str:
    return f"{SEAT_HOLD_CLIENT_PREFIX}:{flight_id}:{client_key}"


def _columns_for_cabin(seat_type_code: str) -> tuple[list[str], int]:
    """Return (column letters, aisle_after_index) for a cabin class."""
    code = seat_type_code.upper()
    if code in ("FIRST", "FST", "BUSINESS", "BUS"):
        return ["A", "B", "C", "D"], 2
    return ["A", "B", "C", "D", "E", "F"], 3


def generate_cabin_layout(flight: Flight) -> CabinLayout:
    """Deterministically build the aircraft's cabin seat map honoring prefetched seat_configs."""
    # Iterate .all() directly to honor airplane__seat_configs__seat_type prefetch cache (no N+1)
    configs = sorted(
        flight.airplane.seat_configs.all(),
        key=lambda cfg: (-cfg.seat_type.price_multiplier, cfg.seat_type.code),
    )

    seats: list[dict] = []
    seat_lookup: dict[str, dict] = {}
    rows: list[dict] = []
    current_row = 1

    for cfg in configs:
        columns, aisle_after = _columns_for_cabin(cfg.seat_type.code)
        unit_price = str(
            (flight.base_price * cfg.seat_type.price_multiplier).quantize(Decimal("0.01"))
        )
        placed = 0
        while placed < cfg.seat_count:
            row_seats: list[dict] = []
            for col in columns:
                if placed >= cfg.seat_count:
                    break
                seat_number = f"{current_row}{col}"
                seat_info = {
                    "seat_number": seat_number,
                    "row": current_row,
                    "column": col,
                    "seat_type_id": str(cfg.seat_type.id),
                    "seat_type_code": cfg.seat_type.code,
                    "seat_type_name": cfg.seat_type.name,
                    "unit_price": unit_price,
                }
                seats.append(seat_info)
                seat_lookup[seat_number] = seat_info
                row_seats.append(seat_info)
                placed += 1
            rows.append(
                {
                    "row_number": current_row,
                    "seat_type_id": str(cfg.seat_type.id),
                    "seat_type_code": cfg.seat_type.code,
                    "seat_type_name": cfg.seat_type.name,
                    "aisle_after": aisle_after,
                    "seats": row_seats,
                }
            )
            current_row += 1

    return CabinLayout(seats=seats, seat_lookup=seat_lookup, rows=rows)


def _occupied_seat_numbers(flight: Flight) -> set[str]:
    from apps.bookings.models import Ticket, TicketStatus

    return {
        s.upper()
        for s in Ticket.objects.filter(flight=flight)
        .exclude(status=TicketStatus.CANCELLED)
        .values_list("seat_number", flat=True)
    }


def _active_holds_map(flight_id: str, seat_numbers: list[str]) -> dict[str, str]:
    """Batch-read active seat hold tokens from Redis/Django cache."""
    if not seat_numbers:
        return {}
    key_to_seat = {_hold_cache_key(flight_id, s): s for s in seat_numbers}
    cached = cache.get_many(list(key_to_seat.keys()))
    return {key_to_seat[k]: str(v) for k, v in cached.items() if v}


def _atomic_compare_and_delete(cache_key: str, expected_token: str) -> bool:
    """Atomically delete `cache_key` only if its value matches `expected_token` (Lua on Redis)."""
    backend_client = getattr(cache, "_cache", None)
    if backend_client is not None and hasattr(backend_client, "get_client"):
        try:
            raw_key = cache.make_and_validate_key(cache_key)
            client = backend_client.get_client(raw_key, write=True)
            serialized = backend_client._serializer.dumps(expected_token)
            deleted = client.eval(_RELEASE_LUA_SCRIPT, 1, raw_key, serialized)
            return bool(deleted)
        except Exception:
            pass
    if cache.get(cache_key) == expected_token:
        cache.delete(cache_key)
        return True
    return False


def get_flight_seat_map(flight: Flight, hold_token: str | None = None) -> dict:
    """Return full interactive cabin seat map with live occupied and Redis-held states."""
    layout = generate_cabin_layout(flight)
    occupied = _occupied_seat_numbers(flight)
    flight_id = str(flight.id)
    holds = _active_holds_map(flight_id, list(layout.seat_lookup.keys()))

    available_count = 0
    held_count = 0
    occupied_count = 0

    enriched_rows = []
    for row in layout.rows:
        enriched_seats = []
        for seat in row["seats"]:
            sn = seat["seat_number"]
            holder = holds.get(sn)
            if sn in occupied:
                seat_status = "OCCUPIED"
                occupied_count += 1
            elif holder:
                seat_status = "HELD_BY_ME" if (hold_token and holder == hold_token) else "HELD"
                held_count += 1
            else:
                seat_status = "AVAILABLE"
                available_count += 1
            enriched_seats.append({**seat, "status": seat_status})
        enriched_rows.append({**row, "seats": enriched_seats})

    return {
        "flight_id": flight_id,
        "flight_number": flight.flight_number,
        "airplane": flight.airplane.model_name,
        "hold_ttl_seconds": DEFAULT_SEAT_HOLD_TTL_SECONDS,
        "summary": {
            "total": len(layout.seats),
            "available": available_count,
            "held": held_count,
            "occupied": occupied_count,
        },
        "rows": enriched_rows,
    }


def hold_seats(
    *,
    flight: Flight,
    seat_numbers: list[str],
    hold_token: str | None = None,
    ttl_seconds: int = DEFAULT_SEAT_HOLD_TTL_SECONDS,
    client_key: str | None = None,
) -> dict:
    """Atomically place a bounded TTL hold on up to MAX_SEATS_PER_HOLD seats in Redis/cache."""
    if flight.status != FlightStatus.SCHEDULED:
        raise SeatHoldValidationError("Seat holds are only allowed on scheduled flights.")

    # Deduplicate while preserving order
    seen: set[str] = set()
    cleaned: list[str] = []
    for raw in seat_numbers:
        if not isinstance(raw, str):
            continue
        sn = raw.strip().upper()
        if sn and sn not in seen:
            seen.add(sn)
            cleaned.append(sn)

    if not cleaned:
        raise SeatHoldValidationError("At least one seat_number is required.")
    if len(cleaned) > MAX_SEATS_PER_HOLD:
        raise SeatHoldValidationError(
            f"You may hold at most {MAX_SEATS_PER_HOLD} seats per request."
        )

    try:
        parsed_ttl = int(ttl_seconds)
    except (TypeError, ValueError) as exc:
        raise SeatHoldValidationError("ttl_seconds must be an integer.") from exc

    ttl = max(MIN_SEAT_HOLD_TTL_SECONDS, min(parsed_ttl, MAX_SEAT_HOLD_TTL_SECONDS))
    token = (hold_token or "").strip() or f"HOLD-{secrets.token_hex(8)}"
    layout = generate_cabin_layout(flight)
    occupied = _occupied_seat_numbers(flight)
    flight_id = str(flight.id)

    for sn in cleaned:
        if sn not in layout.seat_lookup:
            raise SeatHoldConflictError(f"Seat {sn} does not exist on flight {flight.flight_number}.")
        if sn in occupied:
            raise SeatHoldConflictError(f"Seat {sn} is already booked.")

    # Enforce per-client active hold budget on this flight (M-2 anti-DoS)
    client_seats_key = _client_hold_key(flight_id, client_key) if client_key else None
    client_held_set: set[str] = set()
    if client_seats_key:
        existing_list = cache.get(client_seats_key) or []
        if isinstance(existing_list, list):
            # Prune seats whose individual holds already expired
            live_holds = _active_holds_map(flight_id, [str(s) for s in existing_list])
            client_held_set = {s for s in existing_list if s in live_holds}
        projected = client_held_set | set(cleaned)
        if len(projected) > MAX_ACTIVE_HOLDS_PER_CLIENT_FLIGHT:
            raise SeatHoldValidationError(
                f"Maximum active seat holds ({MAX_ACTIVE_HOLDS_PER_CLIENT_FLIGHT}) reached for this flight."
            )

    newly_acquired: list[str] = []
    try:
        for sn in cleaned:
            key = _hold_cache_key(flight_id, sn)
            if cache.add(key, token, timeout=ttl):
                newly_acquired.append(key)
            else:
                current_holder = cache.get(key)
                if current_holder == token:
                    cache.set(key, token, timeout=ttl)
                else:
                    raise SeatHoldConflictError(
                        f"Seat {sn} is currently held by another passenger."
                    )
    except SeatHoldConflictError:
        for key in newly_acquired:
            _atomic_compare_and_delete(key, token)
        raise

    if client_seats_key:
        cache.set(client_seats_key, sorted(client_held_set | set(cleaned)), timeout=ttl)

    return {
        "flight_id": flight_id,
        "hold_token": token,
        "held_seats": cleaned,
        "expires_in_seconds": ttl,
    }


def release_seats(*, flight_id: str, seat_numbers: list[str], hold_token: str) -> dict:
    """Atomically release seat holds owned by hold_token."""
    released: list[str] = []
    for raw in seat_numbers:
        if not isinstance(raw, str):
            continue
        sn = raw.strip().upper()
        if not sn:
            continue
        key = _hold_cache_key(flight_id, sn)
        if _atomic_compare_and_delete(key, hold_token):
            released.append(sn)
    return {"flight_id": flight_id, "released_seats": released}


def verify_and_pick_seats(
    *,
    flight: Flight,
    seat_type_id: str,
    requested_seats: list[str | None],
    hold_token: str | None = None,
) -> tuple[list[str], list[str]]:
    """Validate explicit seat picks (or auto-assign unheld seats) for a booking leg.

    Returns (assigned_seat_numbers, cache_keys_to_release_after_commit).
    """
    layout = generate_cabin_layout(flight)
    occupied = _occupied_seat_numbers(flight)
    flight_id = str(flight.id)

    has_auto_assign = any(not (req and req.strip()) for req in requested_seats)
    if has_auto_assign:
        # Only inspect cabin seats for auto-assign rather than the entire aircraft
        cabin_seat_numbers = [
            s["seat_number"]
            for s in layout.seats
            if s["seat_type_id"] == str(seat_type_id) and s["seat_number"] not in occupied
        ]
        holds = _active_holds_map(flight_id, cabin_seat_numbers)
    else:
        explicit_seats = [req.strip().upper() for req in requested_seats if req and req.strip()]
        cabin_seat_numbers = []
        holds = _active_holds_map(flight_id, explicit_seats)

    assigned: list[str] = []
    used_in_booking: set[str] = set()
    keys_to_release: list[str] = []

    for req in requested_seats:
        if req and req.strip():
            sn = req.strip().upper()
            info = layout.seat_lookup.get(sn)
            if not info:
                raise SeatHoldConflictError(
                    f"Seat {sn} does not exist on flight {flight.flight_number}."
                )
            if info["seat_type_id"] != str(seat_type_id):
                raise SeatHoldConflictError(
                    f"Seat {sn} belongs to {info['seat_type_name']}, not the selected cabin class."
                )
            if sn in occupied or sn in used_in_booking:
                raise SeatHoldConflictError(f"Seat {sn} is already taken.")
            holder = holds.get(sn)
            if holder and holder != hold_token:
                raise SeatHoldConflictError(
                    f"Seat {sn} is temporarily held by another passenger."
                )
            assigned.append(sn)
            used_in_booking.add(sn)
            if holder and hold_token and holder == hold_token:
                keys_to_release.append(_hold_cache_key(flight_id, sn))
        else:
            # Prefer unheld seats first, then own-held seats; NEVER steal seats held by other shoppers
            picked = next(
                (
                    sn
                    for sn in cabin_seat_numbers
                    if sn not in used_in_booking and sn not in holds
                ),
                None,
            )
            if picked is None and hold_token:
                picked = next(
                    (
                        sn
                        for sn in cabin_seat_numbers
                        if sn not in used_in_booking and holds.get(sn) == hold_token
                    ),
                    None,
                )
            if picked is None:
                raise SeatHoldConflictError(
                    "No unheld seats remain in the selected cabin. Please wait or choose another cabin."
                )
            assigned.append(picked)
            used_in_booking.add(picked)
            if hold_token and holds.get(picked) == hold_token:
                keys_to_release.append(_hold_cache_key(flight_id, picked))

    return assigned, keys_to_release
