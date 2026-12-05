# ADR-001: Row-Level Locking (`SELECT FOR UPDATE`) for Seat Allocation

- **Status**: Accepted
- **Date**: 2026-11-24

## Context
Multiple customers can attempt to book the last remaining seats on a flight simultaneously. A naive read-then-insert check (`available >= requested` followed by `Ticket.objects.create`) suffers from a classic check-then-act race condition that causes overselling.

## Decision
Inside `apps.bookings.services.create_booking` and all multi-table mutations (`payments`, `flights`, `copilot`, `maintenance`), wrap state validation and writes in `transaction.atomic()` and acquire PostgreSQL row-level write locks using `select_for_update(of=("self",))` in a strict canonical lock hierarchy (ascending `id` within each table):

`Flight` → `Booking` → `Ticket` → `Payment` → `PaymentRefund` → `RebookingProposal` → `CustomerProfile` → `LoyaltyAccount` (and `Airplane` → `MaintenanceLog`).

## Alternatives Considered
1. **Redis distributed lock (`SET NX EX`)**: Adds clock-skew/TTL expiry edge cases where a lock can expire while PostgreSQL is still committing.
2. **Optimistic concurrency (version column + retries)**: Works well for low contention, but requires retry loops on hot flights and still relies on database transactions.

## Consequences
- **Positive**: Zero overselling and deadlock-free concurrency guaranteed directly by PostgreSQL ACID semantics and verified by multi-threaded `transaction=True` PostgreSQL 16 concurrency tests (`backend/tests/test_concurrency_and_locking.py`).
- **Trade-off**: Concurrent mutations for the *same* flight/booking serialize briefly (milliseconds); independent flights remain fully parallel.
