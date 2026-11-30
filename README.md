# DjangoAir ERP System

**DjangoAir** is a containerized Airline Management ERP backend and operations platform built for high-integrity flight booking, payment processing, and airport ground operations. It solves seat overselling under concurrency, dual-write event loss, and multi-tier airport RBAC by combining PostgreSQL row-level locking (`SELECT FOR UPDATE`), `Idempotency-Key` deduplication, a Transactional Outbox with DLQ replay, and asynchronous Celery/Redis event streaming to mobile WebSockets and HMAC-signed partner webhooks.

> **Documentation**: [Architecture](docs/ARCHITECTURE.md) · [ADRs](docs/adr/README.md) · [API Contracts](docs/API.md) · [UML Diagrams](docs/UML.md) · [Environments & CI/CD](docs/ENVIRONMENTS.md) · [Roadmap](docs/ROADMAP.md)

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

    Nginx["Nginx Reverse Proxy (:8080)"]

    subgraph CoreERP["Core ERP Backend (Python 3.12 / Django 5.2 LTS)"]
        API["Django REST API (Gunicorn WSGI)"]
        Worker["Celery 5 Worker"]
        PDF["ReportLab + QRCode PDF Engine"]
    end

    subgraph DataPlane["Data & Messaging Plane"]
        PG[("PostgreSQL 16\nBookings, Flights, Outbox,\nIdempotency Records")]
        Redis[("Redis 7\nBroker DB0 · Results DB1\nCache DB2 · Pub/Sub")]
    end

    subgraph EdgeServices["Event Consumers & Dev Infrastructure"]
        MobWS["Flask-SocketIO Service\n(gevent · flight/ticket rooms)"]
        WHMock["Webhook Consumer / Mock\n(HMAC-SHA256 V2 + 300s replay check)"]
        SMTP["Mailpit / SMTP Relay"]
    end

    CustUI -->|HTTP| Nginx
    StaffUI -->|HTTP| Nginx
    MobApp -->|"WebSocket /socket.io/"| Nginx

    Nginx -->|"/api/v1/, /admin/"| API
    Nginx -->|"/socket.io/, /mobile-mock/"| MobWS
    Nginx -->|"/mock-webhook/"| WHMock
    Nginx -.->|"Static Vue 3 SPAs"| CustUI
    Nginx -.->|"Static Vue 3 SPAs"| StaffUI

    API -->|"ACID TX + SELECT FOR UPDATE"| PG
    API -->|"on_commit(): enqueue tasks"| Redis
    Redis -->|"Celery Tasks"| Worker
    Worker -->|"Update Outbox / EmailLog"| PG
    Worker -->|"Publish djangoair:events"| Redis
    Worker --> PDF
    PDF -->|"Boarding Pass & Invoice PDFs"| SMTP
    Worker -->|"Signed HTTP Webhooks"| WHMock
    Worker -.->|"Signed HTTP Webhooks"| Partner
    Redis -->|"Pub/Sub Fan-out"| MobWS
    MobWS -->|"Real-time flight_event"| MobApp
```

### Critical Path: Idempotent Booking, Payment & Outbox Relay

```mermaid
sequenceDiagram
    autonumber
    actor Client
    participant API as Django REST API
    participant PG as PostgreSQL 16
    participant Redis as Redis 7 (Broker/PubSub)
    participant Worker as Celery Worker
    participant Consumers as Mobile WS & Webhooks

    Client->>API: POST /api/v1/bookings/ (Idempotency-Key)
    API->>PG: BEGIN TX · SELECT Flight FOR UPDATE
    API->>PG: Validate capacity -> INSERT Booking, Tickets, IdempotencyRecord
    PG-->>API: COMMIT
    API-->>Client: 201 Created (booking_reference, RESERVED)

    Client->>API: POST /api/v1/payments/charge/ (Idempotency-Key)
    API->>PG: BEGIN TX · SELECT Booking FOR UPDATE
    API->>API: Charge Emulated Gateway / Debit Balance
    API->>PG: Update Booking/Tickets -> PAID · INSERT OutboxEvent (PENDING)
    PG-->>API: COMMIT
    API->>Redis: on_commit() -> enqueue relay_outbox_event & confirmation email
    API-->>Client: 200 OK (invoice_number, PAID)

    Redis->>Worker: Consume relay_outbox_event(outbox_id)
    Worker->>Redis: PUBLISH djangoair:events (flight_event)
    Redis-->>Consumers: Socket.IO push to flight:* / ticket:* rooms
    Worker->>Consumers: POST webhook (X-DjangoAir-Signature-V2 + Timestamp)
    Worker->>PG: Mark OutboxEvent PUBLISHED (or DEAD_LETTER after max_attempts)
```

---

## Tech Stack & Key Architectural Decisions

| Layer | Technology | Why It Was Chosen |
| :--- | :--- | :--- |
| **Core API & Domain Model** | Python 3.12, Django 5.2 LTS, Django REST Framework, SimpleJWT, `drf-spectacular` | Battle-tested ORM transactions, declarative serializer validation, stateless JWT auth, and automated OpenAPI 3 schema generation (`/api/v1/docs/`). |
| **Primary Database & Concurrency** | PostgreSQL 16, `psycopg[binary]` v3 | Row-level `SELECT FOR UPDATE` on `Flight` rows prevents concurrent seat overselling using native ACID guarantees instead of fragile Redis TTL locks ([ADR-001](docs/adr/001-row-level-locking-for-seat-allocation.md)). |
| **Reliability Patterns** | Transactional Outbox (`OutboxEvent`), `IdempotencyRecord` (SHA-256), HMAC-SHA256 V2 | Eliminates dual-write drift between DB commits and broker publishes; replays safe client retries (`X-Idempotent-Replayed: true`) and rejects mutated retries with `409 Conflict` ([ADR-002](docs/adr/002-transactional-outbox-and-idempotency.md)). |
| **Async Jobs & Event Bus** | Celery 5, Redis 7 | Keeps slow I/O and CPU work (ReportLab QR boarding-pass PDFs, SMTP email dispatch, outbound HTTP webhooks) off synchronous Gunicorn workers while providing Redis Pub/Sub fan-out. |
| **Real-Time & Partner Microservices** | Flask 3, Flask-SocketIO (`gevent`), Gunicorn | Isolates long-lived WebSocket connections (`mobile_ws`) in a greenlet worker pool separate from WSGI REST workers, plus a standalone HMAC + 300s replay-window webhook receiver (`webhook_mock`). |
| **Access Control (RBAC)** | Custom Email `User`, Ordered Staff Rank (`1..3`) | Enforces ascending operational authority (`Gate Manager` < `Check-in Manager` < `Supervisor`) server-side via composable DRF permission classes ([ADR-003](docs/adr/003-ascending-staff-role-hierarchy.md)). |
| **Observability** | `prometheus-client`, `contextvars` JSON Logging, K8s Probes | Propagates `X-Request-ID`, normalizes UUID/code path cardinality for Prometheus (`/api/v1/metrics/`), and separates liveness (`/health/live/`) from dependency readiness (`/health/ready/`). |
| **Web Clients & Edge Proxy** | Nginx, Webpack 5 multi-compiler, Vue 3, Bootstrap 5 | Serves independent Customer (`/`) and Staff (`/staff/`) SPAs with isolated JWT storage namespaces behind one origin ([ADR-004](docs/adr/004-dual-independent-spas-behind-nginx.md)). |

---

## Quick Start

### 1. Docker Compose (Full Stack — Recommended)

```bash
cp .env.example .env
ENV_FILE=.env docker compose up -d --build
```

On startup (non-`prod`), the backend automatically runs PostgreSQL migrations and idempotently seeds airports, aircraft seat maps, flights, add-on options, promo codes, staff accounts, and a default webhook subscription.

| Service / Interface | URL |
| :--- | :--- |
| **Customer Portal** (Search, Booking, Payment, Personal Cabinet, OAuth2, PDFs) | `http://localhost:8080/` |
| **Staff Operations Portal** (Gate Manager, Check-in Manager, Supervisor) | `http://localhost:8080/staff/` |
| **OpenAPI / Swagger UI** | `http://localhost:8080/api/v1/docs/` |
| **Health Probes** (Live / Ready) | `http://localhost:8080/api/v1/health/live/` · `/ready/` |
| **Prometheus Metrics** | `http://localhost:8080/api/v1/metrics/` |
| **Mobile WebSocket Live Client** | `http://localhost:8080/mobile-mock/` |
| **Webhook HMAC Inspector** | `http://localhost:8080/mock-webhook/` |
| **Mailpit Email Inbox** (Tickets, PDFs & Guest Credentials) | `http://localhost:8025/` |

### 2. Local Backend Setup (Without Docker)

```bash
cd backend
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# Run the backend test suite immediately with in-memory SQLite (no Postgres needed)
USE_SQLITE_FOR_TESTS=1 pytest -v --cov=apps

# Or run against local PostgreSQL + Redis
export DJANGO_SETTINGS_MODULE=config.settings.dev
export POSTGRES_HOST=127.0.0.1 REDIS_URL=redis://127.0.0.1:6379/0
python manage.py migrate && python manage.py seed_demo_data
python manage.py runserver 0.0.0.0:8000
```

### Seeded Demo Credentials & Test Cards

| Role / Account | Credentials | Scope |
| :--- | :--- | :--- |
| **Customer** | `alice@example.com` / `Customer123!` | `$250.00` balance, upcoming & past flights; promos: `WELCOME10` (10%), `FLY50` (`$50`) |
| **Gate Manager (L1)** | `gate@djangoair.local` / `Gate123!` | Lookup tickets & board checked-in passengers by `ticket_code` |
| **Check-in Manager (L2)** | `checkin@djangoair.local` / `Checkin123!` | Counter check-in, attach options, collect luggage fee (+ L1) |
| **Supervisor (L3)** | `supervisor@djangoair.local` / `Supervisor123!` | Manage L1/L2 staff, create/cancel flights, manage options, webhooks & Outbox DLQ (+ L1/L2) |

Emulated Payment Cards: `4242 4242 4242 4242` (Approved) · `4000 0000 0000 0002` (Declined, `402`) · `4000 0000 0000 9995` (Insufficient funds, `402`).

---

## API Overview & Example Payloads

All REST endpoints are versioned under `/api/v1/` and documented interactively at `/api/v1/docs/`. Authenticated calls pass `Authorization: Bearer <access_token>`.

| Domain | Method & Endpoint | Access | Purpose |
| :--- | :--- | :--- | :--- |
| **Auth** | `POST /api/v1/auth/{login,register,refresh,google}/` | Public | JWT issuance, customer signup, Google OAuth2 ID-token login |
| **Auth** | `GET /api/v1/auth/me/` | Authenticated | Current user profile, role rank & balance |
| **Fleet & Search** | `GET /api/v1/fleet/{airports,airplanes,seat-types}/` | Public | Reference fleet data & cabin configurations |
| **Flights** | `GET /api/v1/flights/search/?destination=LHR&date=YYYY-MM-DD&passengers=1` | Public | N+1-free search with live per-cabin seat availability |
| **Bookings** | `POST /api/v1/bookings/` | Public (`Idempotency-Key`) | Atomic seat-locked reservation (`RESERVED`) |
| **Payments** | `POST /api/v1/payments/charge/` | Public (`Idempotency-Key`) | Card/balance settlement, PDF ticket email & outbox event |
| **Cabinet** | `GET /api/v1/cabinet/overview/` · `POST .../tickets/<code>/check-in/` | Authenticated | Self-service trips, online check-in & QR boarding-pass PDF |
| **Staff Ops** | `POST /api/v1/staff/checkin/` · `POST /api/v1/staff/gate/board/` | Check-in+ / Gate+ | Counter check-in + luggage fee; gate boarding by `ticket_code` |
| **Supervisor** | `POST /api/v1/staff/flights/` · `POST .../flights/<id>/cancel/` | Supervisor | Schedule flights; cancel flight with automatic balance refunds |
| **Integrations** | `GET /api/v1/integrations/outbox/` · `POST .../outbox/<id>/replay/` | Supervisor | Inspect webhooks/deliveries and replay dead-lettered outbox events |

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

```json
{
  "booking_reference": "BK-A1B2C3",
  "status": "RESERVED",
  "subtotal_amount": "420.00",
  "discount_amount": "42.00",
  "total_amount": "378.00",
  "tickets": [
    {
      "ticket_code": "DA-9F8E7D6C",
      "seat_number": "E1A",
      "status": "RESERVED"
    }
  ]
}
```

**2. Settle payment & trigger Outbox + PDF email (`POST /api/v1/payments/charge/`):**

```bash
curl -X POST http://localhost:8080/api/v1/payments/charge/ \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: pay-2026-0001" \
  -d '{
    "booking_reference": "BK-A1B2C3",
    "payment_method": "CARD",
    "card_number": "4242424242424242",
    "exp_month": 12,
    "exp_year": 2030,
    "cvv": "424",
    "cardholder_name": "Ada Lovelace"
  }'
```

Outbound webhook deliveries include replay-resistant HMAC-SHA256 headers:

```http
X-DjangoAir-Event: booking.confirmed
X-DjangoAir-Timestamp: 1764420000
X-DjangoAir-Signature-V2: sha256=<hmac_sha256(secret, "<timestamp>.<raw_json_body>")>
```

---

## Testing, Quality Gates & Benchmarks

```bash
make lint           # Ruff static lint check
make security       # Bandit SAST scan on backend/apps & backend/config
make test-env       # Isolated tmpfs PostgreSQL + Redis Pytest suite (>=90% coverage gate)
make test-flask     # Flask mobile_ws (>=70%) & webhook_mock (>=90%) Pytest suites
make test-frontend  # Vitest unit tests for frontend API client
make validate-envs  # Validate base, dev, test, staging, and prod Compose configs
make e2e            # Playwright Chromium E2E across Customer & Staff SPAs
make benchmark      # HTTP concurrency latency & RPS benchmark (or k6 run loadtest/k6_smoke.js)
```

### Benchmark Snapshot (Docker Compose · 3 Gunicorn Workers · Concurrency = 16 · 0% Errors)

| Endpoint | Throughput (RPS) | p50 | p95 | p99 |
| :--- | :---: | :---: | :---: | :---: |
| `GET /api/v1/fleet/airports/` | **276.4** | 56.1 ms | **64.0 ms** | 65.9 ms |
| `GET /api/v1/health/live/` | **227.4** | 29.8 ms | 474.6 ms | 502.5 ms |
| `GET /api/v1/flights/search/` | **52.8** | 290.5 ms | **373.8 ms** | 413.5 ms |

## License

MIT — see [LICENSE](LICENSE).
