# ADR-005: Production Security Hardening, Split Redis Isolation & Lock-Free Payment Boundaries

- **Status**: Accepted
- **Date**: 2026-12-02
- **Release**: `v1.3.0`

## Context

An internal production-readiness audit of DjangoAir ERP (`v1.2.0`) identified several critical security, concurrency, and operational flaws preventing safe deployment for real-money Stripe payments and live passenger PII on a constrained single-node AWS EC2 `t3.small` (2 GiB RAM) host:

1. **Payment PCI-DSS & DB Lock Contention**: Accepting raw card numbers/CVVs in JSON violated PCI-DSS SAQ-A, and calling external Stripe HTTP APIs or running PBKDF2 password hashing inside `SELECT FOR UPDATE` transactions held PostgreSQL row locks across network I/O.
2. **Global Row Locking Deadlocks**: `select_for_update().select_related(...)` without `of=("self",)` acquired row locks on shared `Airport`, `SeatType`, and `Airplane` rows in inconsistent orders, risking deadlocks under concurrent opposite-route bookings or parallel maintenance updates.
3. **Single-Redis Blast Radius & Unauthenticated Memory**: Sharing one unauthenticated 96 MB `noeviction` Redis instance across Celery broker queues, rate-limit throttle counters, seat holds, and PDF caches allowed cache growth or seat-hold floods to stall Celery task brokering.
4. **Blank Production Swagger UI under Strict CSP**: Loading Swagger UI assets from `cdn.jsdelivr.net` with inline bootstrap scripts was blocked by `nginx.prod.conf`'s strict `script-src 'self'` CSP, while `/api/v1/docs/` lacked production admin authentication.
5. **In-Place Hardening of Companion Monitors**: Both `services/mobile_ws` and `services/webhook_mock` remain part of the live showcase topology, so they required production JWT authorization, supervisor-only room guards, PII redaction, and XSS-free external JS/CSS bundles rather than removal.
6. **Scheduled Backups on 2 GiB RAM**: A permanently idling `postgres_backup` sleep-loop container consumed memory 24/7 despite only executing once per day.

## Decision

1. **PCI-DSS SAQ-A Stripe Elements + 3-Phase Lock-Free Payments**:
   - Customer checkout and balance top-ups tokenize cards exclusively in the browser via Stripe Elements (`PaymentIntent` created outside any DB lock at `POST /api/v1/payments/create-intent/`).
   - `charge_booking_payment` uses a 3-phase pattern: (1) short atomic `PENDING` row creation, (2) external gateway HTTP call strictly outside DB transactions, (3) short atomic finalization in canonical `Booking -> Payment` lock order with late-cancellation reconciliation to `CustomerProfile.balance`.
   - Raw PAN/CVV fields are rejected when `PAYMENT_PROVIDER=stripe`; `prod.py` fails fast unless `PAYMENT_PROVIDER=stripe` with real keys, non-default DB/webhook/Flask/Redis passwords, and SMTP configured.
2. **Canonical Row Lock Ordering & `of=("self",)`**:
   - Every `select_for_update()` call specifies `of=("self",)` and acquires locks in strict hierarchy (`Airplane -> MaintenanceLog`, `Flight -> Ticket`, `Booking -> Payment`), backed by PostgreSQL `CheckConstraint`s and partial `UniqueConstraint`s (`uq_ticket_active_flight_seat`, `uq_crew_active_flight_role`).
3. **Split Password-Protected Redis Topology**:
   - **`redis` (64 MB `noeviction` + AOF `redis_data`)**: Dedicated exclusively to Celery broker (`DB0`), Celery results (`DB1`), and Pub/Sub (`djangoair:events`).
   - **`redis_cache` (64 MB `allkeys-lru`)**: Dedicated exclusively to Django cache, DRF throttles, boarding-pass PDF caching, and atomic Lua-scripted seat holds.
4. **Self-Hosted, Admin-Gated OpenAPI / Swagger UI**:
   - Static Swagger UI assets are bundled via `drf-spectacular-sidecar`, collected at Docker build time, served via `WhiteNoiseMiddleware` behind Nginx `location /static/`, and initialized via `SpectacularSwaggerSplitView` (zero `'unsafe-inline'` in `script-src`), gated by `IsAdminUser` in production (`ENABLE_API_DOCS=1`).
5. **Hardened In-Place Companion Services**:
   - `mobile_ws` and `webhook_mock` enforce fail-fast `FLASK_SECRET_KEY`, PyJWT validation against `DJANGO_SECRET_KEY`, supervisor-only `all_events` / event-log access in production, PII redaction, and external static scripts with zero `.innerHTML` sinks.
6. **Zero-Idle Daily Scheduled Backups + Optional Offsite S3**:
   - Replaced the idle `postgres_backup` daemon with a one-shot `postgres_backup` profile triggered daily at `03:00 UTC` via host systemd timer / cron (`scripts/install_backup_schedule.sh` + `scripts/run_daily_backup.sh`), supporting optional `BACKUP_S3_URI` server-side-encrypted offsite sync and `scripts/init_tls_certbot.sh` zero-downtime `--webroot` TLS renewal.

## Consequences

- **Positive**: Eliminates all 5 Critical and 7 High security audit findings; keeps steady-state production container limits at `1,856 MB` (`<= 1,920 MB` on `t3.small`); guarantees zero deadlocks on parallel PostgreSQL 16 workloads; renders `/api/v1/docs/` cleanly under strict CSP.
- **Trade-offs**: Production `.env.prod` requires explicit `REDIS_PASSWORD`, `REDIS_CACHE_URL`, `FLASK_SECRET_KEY`, and Stripe publishable/secret/webhook keys before rollout; automated CD runs strictly after the full CI gate succeeds and pins `DEPLOY_SSH_KNOWN_HOSTS`.

## Addendum (`v1.3.1` — Real Async Stripe Refunds & Disruption Mutual Exclusion)

- **Real Async Stripe Refunds (`PaymentRefund`)**: Supersedes local-only refund status marking for Stripe payments. Cancelling a Stripe-paid flight or claiming a disrupted ticket refund creates a `PaymentRefund(status=PENDING)` record (with `Payment.status = REFUND_PENDING`) and dispatches `execute_stripe_refund.delay(refund_id)` via `transaction.on_commit(...)` to call `stripe.Refund.create(...)` strictly outside DB locks, reconciled via `charge.refunded`/`refund.updated` webhooks and a 2-minute Celery Beat retry task (`retry_pending_stripe_refunds`). `emulated_gateway` / `cabinet_balance` refunds continue crediting `CustomerProfile.balance`.
- **Mutually Exclusive Disruption Resolution (`REFUND` vs `PASSENGER_CHOICE`)**: Supersedes `v1.3.0`'s `Q4=A` debit-back workaround. `POST /api/v1/staff/flights/<pk>/cancel/` defaults to `resolution_mode="REFUND"` (immediate leg refund + `DisruptionResolution.REFUNDED`, permanently blocking `$0` Copilot rebooking) and supports `resolution_mode="PASSENGER_CHOICE"` (marks paid tickets `TicketStatus.DISRUPTED` so passengers choose *either* `$0` Copilot rebooking -> `DisruptionResolution.REBOOKED` *or* 100% leg refund via `POST /api/v1/cabinet/tickets/<ticket_code>/claim-refund/` -> `DisruptionResolution.REFUNDED`, never both). Round-trip bookings with a remaining active leg transition to `BookingStatus.PARTIALLY_CANCELLED`.
