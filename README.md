# DjangoAir ERP System

**DjangoAir (`v1.3.1`)** is a production-hardened, containerized Airline Management ERP platform uniting high-integrity one-way & round-trip flight booking, an interactive cabin seat map with atomic Redis Lua TTL seat holds, **PCI-DSS SAQ-A Stripe Elements** + lock-free 3-phase payments & real async Stripe refunds (`PaymentRefund` ledger, plus local Emulated mode), mutually-exclusive disruption resolution (`REFUND` vs `PASSENGER_CHOICE`), a hardened **AI Disruption & Rebooking Copilot** (BM25 + stemming Policy RAG + Pydantic v2 strict outputs + defense-in-depth guardrails + 36-case non-circular CI eval gate; deterministic local fallback when no LLM API key is configured, live `gemini`/`openai` when configured), **GDPR Privacy & Data Governance** (Art. 15/17/20), **Frequent-Flyer Loyalty Miles & Tiers**, role-governed airport staff operations (**Crew Scheduling**, **Aircraft Maintenance & AOG Grounding**, **Supervisor Revenue & Load-Factor Analytics**), Celery Beat automation, and hardened Flask-SocketIO WebSocket & HMAC-V2 Webhook companion services.

> **Documentation**: [Architecture](docs/ARCHITECTURE.md) · [ADRs](docs/adr/README.md) · [API Contracts](docs/API.md) · [UML Diagrams](docs/UML.md) · [Environments & CI/CD](docs/ENVIRONMENTS.md) · [AWS Live Deployment](docs/DEPLOYMENT_AWS.md) · [Roadmap](docs/ROADMAP.md) · [Contributing](CONTRIBUTING.md)

---

## System Architecture

### Service Topology & Data Flow

```mermaid
graph TD
    subgraph Clients
        CustUI["Customer Browser (/)"]
        StaffUI["Staff Browser (/staff/)"]
        MobApp["Mobile App / WS Client"]
        Partner["Third-Party Partner"]
    end

    Nginx["Nginx Reverse Proxy (TLS 1.3 / Strict CSP / Rate Limits / /static/)"]

    subgraph CoreERP["Core ERP Backend (Python 3.12 / Django 5.2 LTS)"]
        API["Django REST API (Gunicorn gthread + WhiteNoise)"]
        Worker["Celery 5 Worker + Celery Beat"]
        Copilot["AI Copilot + Policy RAG + Guardrails"]
        PDF["ReportLab + QRCode PDF Engine"]
    end

    subgraph DataPlane["Data & Messaging Plane"]
        PG[("PostgreSQL 16\nFlights, Bookings, Crew, Maintenance,\nLoyalty, Privacy, Outbox + 03:00 UTC Backups")]
        RedisBroker[("Redis 7 Broker (AOF · noeviction)\nCelery Broker DB0 · Results DB1 · Pub/Sub")]
        RedisCache[("Redis 7 Cache (allkeys-lru)\nDRF Throttles · PDF Cache · Lua Seat Holds")]
    end

    subgraph EdgeServices["Hardened Companion Services & Observability"]
        MobWS["Flask-SocketIO Service\n(gevent · PyJWT · flight/ticket rooms)"]
        WHMock["Webhook Receiver / Inspector\n(HMAC-SHA256 V2 + 300s replay + PyJWT)"]
        SMTP["SMTP Relay / Mailpit"]
        Obs["Prometheus (Multiproc) + Grafana 11.5 + OTel/Sentry"]
    end

    CustUI -->|HTTPS| Nginx
    StaffUI -->|HTTPS| Nginx
    MobApp -->|"WebSocket /socket.io/"| Nginx

    Nginx -->|"/api/v1/, /admin/, /static/"| API
    Nginx -->|"/socket.io/, /mobile-mock/"| MobWS
    Nginx -->|"/mock-webhook/"| WHMock
    Nginx -.->|"Static Vue 3 SPAs"| CustUI
    Nginx -.->|"Static Vue 3 SPAs"| StaffUI

    API -->|"ACID TX + SELECT FOR UPDATE OF self"| PG
    API --> Copilot
    API -->|"Cache / Throttles / Seat Holds"| RedisCache
    API -->|"on_commit(): enqueue tasks"| RedisBroker
    RedisBroker -->|"Celery Tasks & Beat Schedules"| Worker
    Worker -->|"Update Outbox / EmailLog / GDPR"| PG
    Worker -->|"Publish djangoair:events"| RedisBroker
    Worker --> PDF
    PDF -->|"Boarding Pass & Invoice PDFs"| SMTP
    Worker -->|"SSRF-Guarded Signed Webhooks"| WHMock
    Worker -.->|"SSRF-Guarded Signed Webhooks"| Partner
    RedisBroker -->|"Pub/Sub Fan-out"| MobWS
    MobWS -->|"Real-time flight_event"| MobApp
    Obs -.->|"Scrape / Traces"| API
```

### Critical Path: Idempotent Booking, Lock-Free 3-Phase Stripe Payment & Outbox Relay

```mermaid
sequenceDiagram
    autonumber
    actor Client
    participant API as Django REST API
    participant PG as PostgreSQL 16
    participant Stripe as Stripe Elements / API
    participant Redis as Redis 7 (Broker/PubSub)
    participant Worker as Celery Worker
    participant Consumers as Mobile WS & Webhooks

    Client->>API: POST /api/v1/bookings/ (Actor-scoped Idempotency-Key)
    API->>PG: BEGIN TX · SELECT Flight FOR UPDATE OF self
    API->>PG: Validate capacity & Lua seat holds -> INSERT Booking, Tickets, IdempotencyRecord
    PG-->>API: COMMIT
    API-->>Client: 201 Created (booking_reference, access_token, RESERVED)

    Client->>API: POST /api/v1/payments/create-intent/ (outside DB locks)
    API->>Stripe: Create PaymentIntent (no raw PAN/CVV ever touches Django)
    Stripe-->>API: client_secret + pi_...
    API->>PG: INSERT Payment (PENDING)
    API-->>Client: client_secret -> Stripe Elements confirms card in browser

    Client->>API: POST /api/v1/payments/charge/ (payment_intent_id, Idempotency-Key)
    API->>Stripe: Verify PaymentIntent status (STRICTLY outside DB transaction)
    API->>PG: BEGIN TX · Lock Booking -> Payment (OF self) · Mark PAID · Accrue Miles · INSERT OutboxEvent
    PG-->>API: COMMIT
    API->>Redis: on_commit() -> enqueue relay_outbox_event & signed password-setup email
    API-->>Client: 200 OK (invoice_number, PAID)

    Redis->>Worker: Consume relay_outbox_event(outbox_id) (skip_locked)
    Worker->>Redis: PUBLISH djangoair:events (flight_event)
    Redis-->>Consumers: Socket.IO push to authorized flight:* / ticket:* rooms
    Worker->>Consumers: SSRF-validated POST webhook (X-DjangoAir-Signature-V2 + Timestamp)
    Worker->>PG: Mark OutboxEvent PUBLISHED (or backoff / orphan recovery / DEAD_LETTER)
```

---

## Tech Stack & Key Architectural Decisions

| Layer | Technology | Capabilities & Rationale |
| :--- | :--- | :--- |
| **Core ERP Backend** | Python 3.12, Django 5.2 LTS, DRF (`IsAuthenticated` fail-closed default + `ScopedRateThrottle`), SimpleJWT (15m/7d rotating + blacklist), Pydantic v2, Stripe SDK, `drf-spectacular-sidecar` + WhiteNoise, ReportLab | ACID ORM transactions, transport-agnostic `DomainError` service layer, PCI-DSS SAQ-A Stripe Elements checkout, self-hosted admin-gated Swagger UI (`/api/v1/docs/`), and cached QR boarding-pass PDFs. |
| **AI Copilot & Evals** | Pluggable `gemini` / `openai` (`json_schema` strict, 25s wall-clock budget) / deterministic local fallback orchestrator, BM25 + stemming Policy RAG, Defense-in-Depth Grounding & Injection Guard | Mutually-exclusive disruption resolution (`REFUND` vs `PASSENGER_CHOICE`), deduplicated paid-only single-use HITL `RebookingProposal` (server-authoritative fares/waivers, Unicode/XML untrusted-input isolation, GDPR `AI_COPILOT_PROCESSING` consent) and a **36-case non-circular CI eval gate** (`run_copilot_evals`, `--live-llm` supported). |
| **Extended Airline ERP & GDPR** | `apps.crew`, `apps.maintenance`, `apps.loyalty`, `apps.privacy`, Supervisor SQL Analytics | Pilot type-rating & 10h rest compliance, AOG grounded-aircraft hard guards, Frequent-Flyer tiers (`BRONZE`–`PLATINUM`), GDPR Art. 15/17/20 export & audit-safe full anonymization. |
| **Primary Database & Reliability** | PostgreSQL 16 (`psycopg` v3), Transactional Outbox + Orphan Recovery, Scoped Atomic `IdempotencyRecord`, AST Migration Gate | Canonical `SELECT FOR UPDATE OF self` prevents overselling & deadlocks ([ADR-001](docs/adr/001-row-level-locking-for-seat-allocation.md), [ADR-005](docs/adr/005-production-hardening-and-redis-isolation.md)); DB `CheckConstraint` & partial `UniqueConstraint` invariants; Outbox + idempotency ([ADR-002](docs/adr/002-transactional-outbox-and-idempotency.md)); daily `03:00 UTC` SHA-256 backups + optional S3 SSE. |
| **Async Workers & Split Redis** | Celery 5 Worker + Celery Beat, Split Password-Protected Redis 7 (`redis` AOF `noeviction` + `redis_cache` `allkeys-lru`) | Isolates Celery task brokering & Pub/Sub from cache/throttle/Lua seat-hold evictions ([ADR-005](docs/adr/005-production-hardening-and-redis-isolation.md)); schedules 15m booking expiry, 24h per-leg reminders, 14-day rolling flight schedule + `DEPARTED` transitions, outbox orphan recovery/pruning & GDPR purges. |
| **Hardened Companion Microservices** | Flask 3, Flask-SocketIO (`gevent` + Redis `message_queue`), PyJWT, Gunicorn | Hardened in-place real-time WebSocket monitor (`mobile_ws`) and HMAC-SHA256 V2 + 300s replay-window webhook receiver (`webhook_mock`) with production PyJWT auth, supervisor-only feeds, PII redaction, and XSS-free external JS. |
| **Access Control (RBAC)** | Custom Email `User`, Ordered Staff Rank (`1..3`), Signed Guest Tokens | Server-side ascending operational authority (`Gate Manager` < `Check-in Manager` < `Supervisor`) ([ADR-003](docs/adr/003-ascending-staff-role-hierarchy.md)), signed guest `access_token` for booking/invoice lookup, and explicit Google OAuth linking. |
| **Web Clients, Edge & Observability** | Nginx (`nginx.conf` + `nginx.prod.conf` TLS 1.3/HSTS/strict CSP/`/static/`), Webpack 5 (Node 22 LTS, zero prod demo creds), Vue 3, Bootstrap 5, Prometheus (multiprocess), Grafana 11.5, opt-in OTel, PII-scrubbed Sentry | Independent Customer (`/`) & Staff (`/staff/`) SPAs ([ADR-004](docs/adr/004-dual-independent-spas-behind-nginx.md)), zero `'unsafe-inline'` scripts under prod CSP, Stripe Elements allowlist, and provisioned Grafana dashboards. |

---

## Quick Start

### 1. Docker Compose (Full Stack — Recommended)

```bash
cp .env.dev.example .env
ENV_FILE=.env docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --build

# Optional: launch Prometheus, provisioned Grafana dashboard & Jaeger tracing
make up-observability
```

On startup (dev only), the backend runs PostgreSQL migrations and seeds demo airports, airplanes, one-way & return flights, options, promo codes (`WELCOME10`, `FLY50`, `GOLD20`), crew roster, maintenance logs, Alice's `SILVER` loyalty tier, staff accounts, and a default webhook subscription. Demo seeding is strictly disabled in `staging` and `prod`.

| Service / Interface | URL |
| :--- | :--- |
| **Customer Portal** (Search, Interactive Seat Map, Stripe Elements / Emulated Checkout, Cabinet, Loyalty, AI Copilot, GDPR Privacy Center) | `http://localhost:8080/` |
| **Staff Operations Portal** (Gate Manager, Check-in Manager, Supervisor Analytics, Crew & Maintenance) | `http://localhost:8080/staff/` |
| **Self-Hosted OpenAPI / Swagger UI** (Admin-gated in `staging`/`prod`) | `http://localhost:8080/api/v1/docs/` |
| **Health Probes** (Live / Ready) | `http://localhost:8080/api/v1/health/live/` · `/ready/` |
| **Prometheus Metrics** (Multiprocess aggregated) | `http://localhost:8080/api/v1/metrics/` |
| **Mobile WebSocket Live Monitor** (PyJWT-hardened in prod) | `http://localhost:8080/mobile-mock/` |
| **Webhook HMAC-V2 Inspector** (PyJWT-hardened in prod) | `http://localhost:8080/mock-webhook/` |
| **Mailpit Email Inbox** (Signed Password Setup, Tickets, PDFs & 24h Reminders) | `http://localhost:8025/` |
| **Grafana Dashboard** (`--profile observability`) | `http://localhost:3000/` |
| **Prometheus UI** (`--profile observability`) | `http://localhost:9090/` |
| **Jaeger Tracing UI** (`--profile observability`, requires `OTEL_TRACES_ENABLED=1`) | `http://localhost:16686/` |

### 2. Live Production Deployment (AWS EC2 `t3.small` + DuckDNS + Let's Encrypt)

See [docs/DEPLOYMENT_AWS.md](docs/DEPLOYMENT_AWS.md) for the complete `v1.3.0` copy-paste runbook using `scripts/bootstrap_vps.sh`, zero-downtime `scripts/init_tls_certbot.sh`, host-scheduled `scripts/install_backup_schedule.sh` (`03:00 UTC` + optional S3 SSE), automatic-rollback `scripts/deploy_prod.sh`, and CI-gated GitHub Actions SSH deployments.

### 3. Local Backend Setup (Without Docker)

```bash
cd backend
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt

# Run the backend test suite immediately with in-memory SQLite (migrations excluded from coverage)
USE_SQLITE_FOR_TESTS=1 pytest -v --cov=apps --cov=config --cov=scripts

# Or run against local PostgreSQL 16 + Redis 7 (runs full concurrency & CheckConstraint tests)
export DJANGO_SETTINGS_MODULE=config.settings.dev
export POSTGRES_HOST=127.0.0.1 REDIS_URL=redis://127.0.0.1:6379/0 REDIS_CACHE_URL=redis://127.0.0.1:6379/2
python manage.py migrate && python manage.py seed_demo_data
python manage.py runserver 0.0.0.0:8000
```

### Dev-Only Seeded Demo Credentials & Emulated Test Cards

> Demo quick-fill buttons and credentials are stripped at Webpack build time in production (`ENABLE_DEMO_CREDS=false`).

| Role / Account | Credentials | Scope |
| :--- | :--- | :--- |
| **Customer** | `alice@example.com` / `Customer123!` | `$250.00` balance, `SILVER` SkyMiles tier (`4,500` mi), upcoming & past flights; promos: `WELCOME10` (10%), `FLY50` (`$50`), `GOLD20` (20%, authenticated `GOLD`+) |
| **Gate Manager (L1)** | `gate@djangoair.local` / `Gate123!` | Lookup tickets & board checked-in passengers by `ticket_code` (blocked if aircraft is `GROUNDED`) |
| **Check-in Manager (L2)** | `checkin@djangoair.local` / `Checkin123!` | Counter check-in, attach options, collect luggage fee, view crew & maintenance (+ L1) |
| **Supervisor (L3)** | `supervisor@djangoair.local` / `Supervisor123!` | Revenue & Load-Factor Analytics, Crew Scheduling, Maintenance/Grounding, Flights, Staff, Options, Webhooks & Outbox DLQ (+ L1/L2) |

Emulated Payment Cards (dev/test only, `PAYMENT_PROVIDER=emulated`): `4242 4242 4242 4242` (Approved) · `4000 0000 0000 0002` (Declined, `402`) · `4000 0000 0000 9995` (Insufficient funds, `402`). Production requires `PAYMENT_PROVIDER=stripe` with Stripe Elements tokenization.

---

## API Overview & Example Payloads

All REST endpoints are versioned under `/api/v1/` and documented interactively at `/api/v1/docs/` (admin-gated in production). Authenticated calls pass `Authorization: Bearer <access_token>`.

| Domain | Method & Endpoint | Access | Purpose |
| :--- | :--- | :--- | :--- |
| **Auth & Security** | `POST /api/v1/auth/{login,register,refresh,logout,google,google/link,password/change,password/reset,password/reset/confirm}/` | Public / Auth | Rotating blacklisted JWTs (15m/7d), local JWKS Google OAuth2 + explicit linking, strong password reset/change |
| **Fleet & Search** | `GET /api/v1/flights/search/?destination=LHR&date=YYYY-MM-DD&passengers=1` | Public | SQL-filtered, N+1-free one-way & round-trip search with live cabin availability |
| **Seat Holds** | `GET/POST/DELETE /api/v1/flights/<id>/seat-map/` · `.../seat-holds/` | Public (Throttled) | Interactive cabin seat map & bounded atomic Redis Lua TTL seat holds (max 4 seats / 600s) |
| **Bookings** | `POST /api/v1/bookings/` · `GET /api/v1/bookings/<ref>/` | Public (`Idempotency-Key`) / Owner or Signed Guest Token | Atomic seat-locked reservation (`RESERVED`) returning `access_token` for guest lookup |
| **Payments** | `GET /api/v1/payments/config/` · `POST .../create-intent/` · `POST .../charge/` · `POST .../webhooks/stripe/` | Public (`Idempotency-Key`) / Stripe Sig | Stripe Elements PCI-DSS checkout, 3-phase lock-free settlement, verified webhook reconciliation & signed invoice PDFs |
| **Cabinet & Loyalty** | `GET /api/v1/cabinet/overview/` · `POST .../balance/top-up/` · `GET /api/v1/loyalty/me/` | Authenticated | Self-service trips, idempotent ledgered top-ups, online check-in, Redis-cached QR PDFs & SkyMiles |
| **AI Copilot** | `POST /api/v1/copilot/assist/` · `POST .../proposals/<id>/{confirm,reject}/` | Authenticated + AI Consent | Grounded Policy RAG disruption copilot & paid-only single-use HITL rebooking |
| **GDPR Privacy** | `GET/POST /api/v1/privacy/{consents,export,erase}/` | Authenticated | Consent ledger (`AI_COPILOT_PROCESSING` etc.), Art. 15/20 JSON export & Art. 17 accounting-safe full erasure |
| **Staff Ops** | `POST /api/v1/staff/checkin/` · `POST /api/v1/staff/gate/board/` | Check-in+ / Gate+ | Counter check-in + luggage fee; gate boarding with grounded-fleet guard |
| **Supervisor ERP** | `GET /api/v1/staff/analytics/` · `/staff/{crew,maintenance,flights}/` | Supervisor | Revenue/load-factor analytics, crew type-rating/rest, maintenance & flights |
| **Integrations** | `GET /api/v1/integrations/outbox/` · `POST .../outbox/<id>/replay/` | Supervisor | SSRF-guarded webhook subscriptions, redacted delivery audit & async dead-letter replay |

### Example: Idempotent Booking & Payment Flow

**1. Create a seat-locked booking (`POST /api/v1/bookings/`):**

```bash
curl -X POST http://localhost:8080/api/v1/bookings/ \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: booking-2026-0001" \
  -d '{
    "flight_id": "<flight-uuid>",
    "seat_type_id": "<economy-uuid>",
    "contact_email": "ada@example.com",
    "discount_code": "WELCOME10",
    "passengers": [
      {"first_name": "Ada", "last_name": "Lovelace", "document_number": "DE998877"}
    ]
  }'
```

**2. Settle payment (`POST /api/v1/payments/charge/` — Stripe Elements `payment_intent_id` in prod, or Emulated card in dev):**

```bash
# Production (after Stripe Elements confirms client_secret from POST /api/v1/payments/create-intent/)
curl -X POST https://djangoair-erp.duckdns.org/api/v1/payments/charge/ \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: pay-2026-0001" \
  -d '{
    "booking_reference": "BK-A1B2C3D4E5F6",
    "payment_method": "CARD",
    "payment_intent_id": "pi_3Qx..."
  }'
```

Outbound webhook deliveries are SSRF-validated against private/IMDS networks and include replay-resistant HMAC-SHA256 headers:

```http
X-DjangoAir-Event: booking.confirmed
X-DjangoAir-Timestamp: 1764420000
X-DjangoAir-Signature-V2: sha256=<hmac_sha256(secret, "<timestamp>.<raw_json_body>")>
```

---

## Testing, Quality Gates, Evals & Benchmarks

```bash
make lint             # Ruff static lint check (backend + companion Flask services)
make typecheck        # Mypy with django-stubs & drf-stubs (0 errors across apps/ & config/)
make security         # Bandit SAST scan on backend/apps & backend/config
make check-migrations # AST zero-downtime migration safety gate (indexes, locks, constraints)
make test-env         # Isolated tmpfs PostgreSQL 16 + real Redis 7 Pytest (>=90% honest coverage, migrations omitted)
make evals            # 36-case non-circular AI Copilot RAG, structured output, hallucination & tool-injection eval gate
make test-flask       # Flask mobile_ws (>=85%) & webhook_mock (>=90%) Pytest suites
make test-frontend    # Vitest unit & Vue Test Utils component suite
make validate-envs    # Validate base, dev, test, staging, and prod Compose configs
make e2e              # Playwright Chromium E2E across Customer SPA, Staff SPA, Swagger UI & hardened monitors
make backup-db        # Compressed PostgreSQL backup with relative SHA-256 checksum & optional S3 SSE sync
make benchmark        # HTTP concurrency latency & RPS benchmark (--include-writes supported; or k6 run loadtest/k6_smoke.js)
```

## License

MIT — see [LICENSE](LICENSE).
