# DjangoAir ERP System — Architecture & Module Decomposition (`v1.3.1`)

## 1. Architectural Overview

**DjangoAir** is an enterprise Airline Management ERP platform uniting passenger-facing booking, PCI-DSS SAQ-A Stripe Elements payment processing & real async Stripe refunds, Personal Cabinet self-service, an AI Disruption & Rebooking Copilot, GDPR Privacy & Data Governance, Frequent-Flyer Loyalty, role-governed airport staff operations, crew & maintenance compliance, asynchronous notifications, and hardened real-time WebSocket & webhook companion services.

```mermaid
flowchart LR
    CustomerBrowser["Customer Browser"] -->|"HTTPS /"| Nginx["Nginx Reverse Proxy\n(TLS 1.3 · Strict CSP · /static/)"]
    StaffBrowser["Staff Browser"] -->|"HTTPS /staff/"| Nginx
    MobileClient["Mobile App / WS Client"] -->|"WSS /socket.io/"| Nginx

    Nginx -->|"/ (static)"| CustomerSPA["Customer SPA (Vue 3 + Stripe Elements)"]
    Nginx -->|"/staff/ (static)"| StaffSPA["Staff SPA (Vue 3 + Bootstrap 5)"]
    Nginx -->|"/api/v1/, /admin/, /static/"| DjangoAPI["Django 5.2 + DRF (Gunicorn gthread + WhiteNoise)"]
    Nginx -->|"/socket.io/ & /mobile-mock/"| FlaskWS["Hardened Mobile WS Service (PyJWT)"]
    Nginx -->|"/mock-webhook/"| FlaskWebhook["Hardened Webhook Receiver (HMAC-V2 + PyJWT)"]

    DjangoAPI --> Postgres["PostgreSQL 16\n(CheckConstraints · Partial Unique Indexes)"]
    DjangoAPI --> RedisBroker["Redis 7 Broker\n(Password · AOF · noeviction)"]
    DjangoAPI --> RedisCache["Redis 7 Cache\n(Password · allkeys-lru · Lua Holds)"]
    RedisBroker --> CeleryWorker["Celery 5 Worker + Beat"]
    CeleryWorker --> Postgres
    CeleryWorker -->|"SMTP Emails + PDFs"| SMTP["Transactional SMTP / Mailpit"]
    CeleryWorker -->|"SSRF-Guarded HMAC-V2 Webhooks"| FlaskWebhook
    RedisBroker -->|"PubSub Events"| FlaskWS
```

## 2. Service & Module Decomposition

### Django Core ERP (`backend/apps/`)

All business services (`services.py`, `oauth.py`, `agent.py`) are decoupled from DRF and raise transport-agnostic `DomainError` exceptions mapped to JSON responses by `apps.integrations.exceptions.domain_exception_handler`.

| App | Responsibility | Key Entities |
| :--- | :--- | :--- |
| **`accounts`** | Custom email-based authentication, rotating blacklisted JWTs (`15m`/`7d`), password reset/change, local JWKS Google OAuth2 + explicit account linking (`/auth/google/link/`), customer balance, and ascending Staff RBAC (`Gate` < `Check-in` < `Supervisor`). | `User`, `CustomerProfile`, `SocialAccount` |
| **`fleet`** | Airline physical assets, operational status (`ACTIVE`/`MAINTENANCE`/`GROUNDED`), and cabin capacity configurations. | `Airport`, `Airplane`, `SeatType`, `AirplaneSeatConfig` |
| **`flights`** | One-way & round-trip flight schedules, SQL-filtered availability search, Redis Lua TTL seat holds, options, Supervisor analytics (with partial/full refund accounting), and `REFUND`/`PASSENGER_CHOICE` disruption cancellation. | `Flight`, `Option` |
| **`bookings`** | Canonical `select_for_update(of=("self",))` seat reservation, 48-bit booking/ticket codes, signed guest `access_token`, Redis-cached QR boarding-pass PDFs, `PARTIALLY_CANCELLED` round-trip & `DISRUPTED` resolution tracking (`claim-refund`), online & counter check-in, and gate boarding with grounded-aircraft guard. | `Booking`, `Passenger`, `Ticket`, `TicketOption`, `Discount` |
| **`payments`** | PCI-DSS SAQ-A Stripe Elements (`PaymentIntent`) & dev Emulated gateway, 3-phase lock-free card settlement, real async `stripe.Refund.create` via `PaymentRefund` ledger + Celery retry beat, verified Stripe webhook state machine (`charge.refunded`/`refund.updated` + crash recovery), ledgered balance top-ups, and itemized PDF invoices. | `Payment`, `PaymentRefund` |
| **`copilot`** | BM25 + stemming Policy RAG + Pydantic v2 structured output + defense-in-depth guardrails (Unicode normalization, XML untrusted-input isolation, multi-currency & secret leak verifier) + paid-only deduplicated HITL rebooking (mutually exclusive with refund; deterministic local fallback vs live `gemini`/`openai`; 36-case non-circular CI eval gate). | `RebookingProposal` |
| **`crew`** | Pilot & cabin-crew roster, aircraft type-rating validation, 10-hour minimum rest enforcement, and active-role partial unique constraints. | `CrewMember`, `FlightCrewAssignment` |
| **`maintenance`** | Aircraft inspection/repair logs with canonical `Airplane -> MaintenanceLog` lock order and automatic AOG grounding / flight-scheduling blocks. | `MaintenanceLog` |
| **`loyalty`** | Frequent-Flyer SkyMiles ledger (`BRONZE`–`PLATINUM`), miles accrual/redemption, expiry, and authenticated tier-gated promos. | `LoyaltyAccount`, `MilesTransaction` |
| **`privacy`** | Immutable GDPR consent ledger (incl. `AI_COPILOT_PROCESSING`), Art. 15/20 DSAR JSON exports, and Art. 17 accounting-safe full PII anonymization + JWT revocation. | `ConsentRecord`, `DataSubjectRequest` |
| **`notifications`** | Asynchronous Celery email workers delivering signed one-time password-setup links, itemized PDFs, per-leg 24h reminders, and cancellation notices. | `EmailLog` |
| **`integrations`** | Transactional Outbox (`skip_locked` + orphan `attempts=0` recovery + pruning), actor-scoped atomic `IdempotencyRecord`, DNS-rebinding & IMDS SSRF-safe webhook dispatcher, multiprocess Prometheus metrics, and recursive PII scrubbing (`pii.py`). | `OutboxEvent`, `IdempotencyRecord`, `WebhookSubscription`, `WebhookDelivery` |

### Hardened Companion Microservices (`services/`)

1. **`services/mobile_ws` (Flask + Flask-SocketIO + gevent)**
   - Connects to password-protected Redis Pub/Sub (`djangoair:events`) and uses `message_queue=REDIS_URL` for multi-worker fan-out.
   - Enforces fail-fast `FLASK_SECRET_KEY`, PyJWT verification against `DJANGO_SECRET_KEY`, supervisor-only `all_events` room & `/mobile-mock/events` access in production, passenger PII redaction, and XSS-free external JS/CSS (`/mobile-mock/static/`).
2. **`services/webhook_mock` (Flask)**
   - Verifies `X-DjangoAir-Signature-V2` + `X-DjangoAir-Timestamp` (300s replay window) on `POST /mock-webhook/events`.
   - Enforces fail-fast secrets, supervisor PyJWT auth on production `GET`/`DELETE /mock-webhook/events`, PII redaction, and XSS-free external JS/CSS (`/mock-webhook/static/`).

### Independent Web Interfaces (`frontend/`)

Webpack 5 (Node 22 LTS) compiles two independent Vue 3 + Bootstrap 5 SPAs (stripping all demo credentials when `ENABLE_DEMO_CREDS=false`):
- **Customer Interface (`/`)**: Flight search (one-way & round-trip) -> Interactive Cabin Seat Map -> Stripe Elements / Emulated Checkout with `Idempotency-Key` -> Signed Guest Confirmation & Invoice PDF -> Personal Cabinet (automatic 401 refresh-token rotation + server logout, password reset/change, Google linking, Loyalty, GDPR-consented AI Copilot, Privacy Center).
- **Staff Interface (`/staff/`)**: Role-gated operations portal enforcing `Gate Manager (L1)` < `Check-in Manager (L2)` < `Supervisor (L3)`.

## 3. Role Hierarchy & Access Matrix

| Capability | Customer | Gate Manager (L1) | Check-in Manager (L2) | Supervisor (L3) |
| :--- | :---: | :---: | :---: | :---: |
| Search flights, hold seats, book & pay | Yes | — | — | — |
| Personal Cabinet, Loyalty, Copilot, GDPR | Yes | — | — | — |
| Board passenger at gate (`ticket_code`) | — | Yes | Yes | Yes |
| Counter check-in, options, luggage fee & view crew/maintenance | — | — | Yes | Yes |
| Analytics, Crew assignment, Maintenance/AOG, Flights, Staff, Webhooks, Outbox DLQ, Prod WS/Webhook Monitors | — | — | — | Yes |
| Django Admin & Prod Swagger UI (`/api/v1/docs/`) | — | — | — | Staff/Admin (`is_staff`) |
