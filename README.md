# DjangoAir ERP System

**DjangoAir** is an enterprise containerized Airline Management ERP platform uniting high-integrity one-way & round-trip flight booking, an interactive cabin seat map with Redis TTL seat holds, pluggable payment gateways (Emulated + Stripe Sandbox/Webhooks), an **AI Disruption & Rebooking Copilot** (Policy RAG + Pydantic v2 structured outputs + hallucination guardrails + 22-case CI eval gate), **GDPR Privacy & Data Governance** (Art. 15/17/20), **Frequent-Flyer Loyalty Miles & Tiers**, role-governed airport staff operations (**Crew Scheduling**, **Aircraft Maintenance & Grounded-Fleet Checks**, **Supervisor Revenue & Load-Factor Analytics**), Celery Beat automation, real-time Flask-SocketIO WebSockets, and HMAC-signed partner webhooks.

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

    Nginx["Nginx Reverse Proxy (TLS 1.3 / CSP / Rate Limits)"]

    subgraph CoreERP["Core ERP Backend (Python 3.12 / Django 5.2 LTS)"]
        API["Django REST API (Gunicorn WSGI)"]
        Worker["Celery 5 Worker + Celery Beat"]
        Copilot["AI Copilot + Policy RAG + Guardrails"]
        PDF["ReportLab + QRCode PDF Engine"]
    end

    subgraph DataPlane["Data & Messaging Plane"]
        PG[("PostgreSQL 16\nFlights, Bookings, Crew, Maintenance,\nLoyalty, Privacy, Outbox + Daily Backups")]
        Redis[("Redis 7\nBroker DB0 · Results DB1\nCache & Seat Holds DB2 · Pub/Sub")]
    end

    subgraph EdgeServices["Event Consumers & Observability"]
        MobWS["Flask-SocketIO Service\n(gevent · flight/ticket rooms)"]
        WHMock["Webhook Consumer / Mock\n(HMAC-SHA256 V2 + 300s replay check)"]
        SMTP["SMTP Relay / Mailpit"]
        Obs["Prometheus + Grafana 11.5 + OTel/Sentry"]
    end

    CustUI -->|HTTPS| Nginx
    StaffUI -->|HTTPS| Nginx
    MobApp -->|"WebSocket /socket.io/"| Nginx

    Nginx -->|"/api/v1/, /admin/"| API
    Nginx -->|"/socket.io/, /mobile-mock/"| MobWS
    Nginx -->|"/mock-webhook/"| WHMock
    Nginx -.->|"Static Vue 3 SPAs"| CustUI
    Nginx -.->|"Static Vue 3 SPAs"| StaffUI

    API -->|"ACID TX + SELECT FOR UPDATE"| PG
    API --> Copilot
    API -->|"on_commit(): enqueue tasks"| Redis
    Redis -->|"Celery Tasks & Beat Schedules"| Worker
    Worker -->|"Update Outbox / EmailLog / GDPR"| PG
    Worker -->|"Publish djangoair:events"| Redis
    Worker --> PDF
    PDF -->|"Boarding Pass & Invoice PDFs"| SMTP
    Worker -->|"Signed HTTP Webhooks"| WHMock
    Worker -.->|"Signed HTTP Webhooks"| Partner
    Redis -->|"Pub/Sub Fan-out"| MobWS
    MobWS -->|"Real-time flight_event"| MobApp
    Obs -.->|"Scrape / Traces"| API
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
    API->>PG: Validate capacity & seat holds -> INSERT Booking, Tickets, IdempotencyRecord
    PG-->>API: COMMIT
    API-->>Client: 201 Created (booking_reference, RESERVED)

    Client->>API: POST /api/v1/payments/charge/ (Idempotency-Key)
    API->>PG: BEGIN TX · SELECT Booking FOR UPDATE
    API->>API: Charge Stripe / Emulated Gateway or Debit Balance
    API->>PG: Update Booking/Tickets -> PAID · Accrue Loyalty Miles · INSERT OutboxEvent
    PG-->>API: COMMIT
    API->>Redis: on_commit() -> enqueue relay_outbox_event & confirmation email
    API-->>Client: 200 OK (invoice_number, PAID)

    Redis->>Worker: Consume relay_outbox_event(outbox_id)
    Worker->>Redis: PUBLISH djangoair:events (flight_event)
    Redis-->>Consumers: Socket.IO push to flight:* / ticket:* rooms
    Worker->>Consumers: POST webhook (X-DjangoAir-Signature-V2 + Timestamp)
    Worker->>PG: Mark OutboxEvent PUBLISHED (or schedule exponential backoff / DEAD_LETTER)
```

---

## Tech Stack & Key Architectural Decisions

| Layer | Technology | Capabilities & Rationale |
| :--- | :--- | :--- |
| **Core ERP Backend** | Python 3.12, Django 5.2 LTS, DRF (`ScopedRateThrottle`), SimpleJWT, Pydantic v2, Stripe SDK, `drf-spectacular`, ReportLab | ACID ORM transactions, stateless JWT auth, pluggable payment gateways, automated OpenAPI 3 docs (`/api/v1/docs/`), and QR boarding-pass PDFs. |
| **AI Copilot & Evals** | Pluggable `gemini` / `openai` (`json_schema` strict) / `deterministic` orchestrator, TF-IDF Policy RAG, Grounding Guard | Human-in-the-loop `RebookingProposal`, post-generation hallucination & prompt-injection checks, and a 22-case CI eval gate (`run_copilot_evals`). |
| **Extended Airline ERP & GDPR** | `apps.crew`, `apps.maintenance`, `apps.loyalty`, `apps.privacy`, Supervisor SQL Analytics | Pilot type-rating & 10h rest compliance, AOG grounded-aircraft hard guards, Frequent-Flyer tiers (`BRONZE`–`PLATINUM`), GDPR Art. 15/17/20 export & audit-safe anonymization. |
| **Primary Database & Reliability** | PostgreSQL 16 (`psycopg` v3), Transactional Outbox, `IdempotencyRecord`, AST Migration Gate | Row-level `SELECT FOR UPDATE` prevents overselling ([ADR-001](docs/adr/001-row-level-locking-for-seat-allocation.md)); Outbox + idempotency eliminate dual-write drift ([ADR-002](docs/adr/002-transactional-outbox-and-idempotency.md)); daily SHA-256 backups. |
| **Async Workers & Event Bus** | Celery 5 Worker + Celery Beat, Redis 7 | Offloads PDF/SMTP/webhook I/O, powers TTL seat holds & Pub/Sub fan-out, and schedules 15m unpaid-booking expiry, 24h reminders, outbox retries & GDPR purges. |
| **Real-Time & Partner Microservices** | Flask 3, Flask-SocketIO (`gevent`), Gunicorn | Isolates long-lived WebSockets (`mobile_ws`) plus an HMAC-SHA256 V2 + 300s replay-window webhook receiver (`webhook_mock`). |
| **Access Control (RBAC)** | Custom Email `User`, Ordered Staff Rank (`1..3`) | Server-side ascending operational authority (`Gate Manager` < `Check-in Manager` < `Supervisor`) ([ADR-003](docs/adr/003-ascending-staff-role-hierarchy.md)). |
| **Web Clients, Edge & Observability** | Nginx (`nginx.conf` + `nginx.prod.conf` TLS 1.3/HSTS/CSP/`limit_req`), Webpack 5, Vue 3, Bootstrap 5, Prometheus, Grafana 11.5, OTel, Sentry | Independent Customer (`/`) & Staff (`/staff/`) SPAs ([ADR-004](docs/adr/004-dual-independent-spas-behind-nginx.md)), PII-scrubbed JSON logs/Sentry, and provisioned Grafana dashboards. |

---

## Quick Start

### 1. Docker Compose (Full Stack — Recommended)

```bash
cp .env.example .env
ENV_FILE=.env docker compose up -d --build

# Optional: launch Prometheus, provisioned Grafana dashboard & Jaeger tracing
make up-observability
```

On startup (non-`prod`), the backend automatically runs PostgreSQL migrations and seeds demo airports, airplanes, one-way & return flights, options, promo codes (`WELCOME10`, `FLY50`, `GOLD20`), crew roster, maintenance logs, Alice's `SILVER` loyalty tier, staff accounts, and a default webhook subscription.

| Service / Interface | URL |
| :--- | :--- |
| **Customer Portal** (Search, Interactive Seat Map, Payments, Cabinet, Loyalty, AI Copilot, GDPR Privacy Center) | `http://localhost:8080/` |
| **Staff Operations Portal** (Gate Manager, Check-in Manager, Supervisor Analytics, Crew & Maintenance) | `http://localhost:8080/staff/` |
| **OpenAPI / Swagger UI** | `http://localhost:8080/api/v1/docs/` |
| **Health Probes** (Live / Ready) | `http://localhost:8080/api/v1/health/live/` · `/ready/` |
| **Prometheus Metrics** | `http://localhost:8080/api/v1/metrics/` |
| **Mobile WebSocket Live Client** | `http://localhost:8080/mobile-mock/` |
| **Webhook HMAC Inspector** | `http://localhost:8080/mock-webhook/` |
| **Mailpit Email Inbox** (Tickets, PDFs & 24h Reminders) | `http://localhost:8025/` |
| **Grafana Dashboard** (`--profile observability`, default `admin` / `djangoair_grafana`) | `http://localhost:3000/` |
| **Prometheus UI** (`--profile observability`) | `http://localhost:9090/` |
| **Jaeger Tracing UI** (`--profile observability`) | `http://localhost:16686/` |

### 2. Live Production Deployment (AWS EC2 + Free DuckDNS + Let's Encrypt)

See [docs/DEPLOYMENT_AWS.md](docs/DEPLOYMENT_AWS.md) for the complete copy-paste runbook using `scripts/bootstrap_vps.sh`, `scripts/init_tls_certbot.sh`, `scripts/deploy_prod.sh`, and automated GitHub Actions SSH deployments.

### 3. Local Backend Setup (Without Docker)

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
| **Customer** | `alice@example.com` / `Customer123!` | `$250.00` balance, `SILVER` SkyMiles tier (`4,500` mi), upcoming & past flights; promos: `WELCOME10` (10%), `FLY50` (`$50`), `GOLD20` (20%, `GOLD`+) |
| **Gate Manager (L1)** | `gate@djangoair.local` / `Gate123!` | Lookup tickets & board checked-in passengers by `ticket_code` (blocked if aircraft is `GROUNDED`) |
| **Check-in Manager (L2)** | `checkin@djangoair.local` / `Checkin123!` | Counter check-in, attach options, collect luggage fee, view crew & maintenance (+ L1) |
| **Supervisor (L3)** | `supervisor@djangoair.local` / `Supervisor123!` | Revenue & Load-Factor Analytics, Crew Scheduling, Maintenance/Grounding, Flights, Staff, Options, Webhooks & Outbox DLQ (+ L1/L2) |

Emulated Payment Cards (`PAYMENT_PROVIDER=emulated`): `4242 4242 4242 4242` (Approved) · `4000 0000 0000 0002` (Declined, `402`) · `4000 0000 0000 9995` (Insufficient funds, `402`).

---

## API Overview & Example Payloads

All REST endpoints are versioned under `/api/v1/` and documented interactively at `/api/v1/docs/`. Authenticated calls pass `Authorization: Bearer <access_token>`.

| Domain | Method & Endpoint | Access | Purpose |
| :--- | :--- | :--- | :--- |
| **Auth** | `POST /api/v1/auth/{login,register,refresh,google}/` | Public | JWT issuance, customer signup, Google OAuth2 ID-token login |
| **Fleet & Search** | `GET /api/v1/flights/search/?destination=LHR&date=YYYY-MM-DD&passengers=1` | Public | N+1-free one-way & round-trip search with live cabin availability |
| **Seat Holds** | `GET/POST /api/v1/flights/<id>/seat-map/` · `.../seat-holds/` | Public | Interactive cabin seat map & atomic Redis TTL seat holds |
| **Bookings** | `POST /api/v1/bookings/` | Public (`Idempotency-Key`) | Atomic seat-locked reservation (`RESERVED`) |
| **Payments** | `POST /api/v1/payments/charge/` · `.../webhooks/stripe/` | Public (`Idempotency-Key`) | Stripe/Emulated/Balance settlement, miles accrual, PDF email & outbox |
| **Cabinet & Loyalty** | `GET /api/v1/cabinet/overview/` · `GET /api/v1/loyalty/me/` | Authenticated | Self-service trips, online check-in, QR PDFs & SkyMiles ledger |
| **AI Copilot** | `POST /api/v1/copilot/chat/` · `.../proposals/<id>/confirm/` | Authenticated | Grounded Policy RAG disruption copilot & human-in-the-loop rebooking |
| **GDPR Privacy** | `GET/POST /api/v1/privacy/{consents,export,erase}/` | Authenticated | Consent ledger, Art. 15/20 JSON export & Art. 17 accounting-safe erasure |
| **Staff Ops** | `POST /api/v1/staff/checkin/` · `POST /api/v1/staff/gate/board/` | Check-in+ / Gate+ | Counter check-in + luggage fee; gate boarding with grounded-fleet guard |
| **Supervisor ERP** | `GET /api/v1/staff/analytics/` · `/staff/{crew,maintenance,flights}/` | Supervisor | Revenue/load-factor analytics, crew type-rating/rest, maintenance & flights |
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

## Testing, Quality Gates, Evals & Benchmarks

```bash
make lint             # Ruff static lint check
make typecheck        # Mypy strict type check
make security         # Bandit SAST scan on backend/apps & backend/config
make check-migrations # AST zero-downtime migration safety gate
make test-env         # Isolated tmpfs PostgreSQL + Redis Pytest suite (>=90% coverage gate)
make evals            # 22-case quantitative AI Copilot RAG, structured output & hallucination eval gate
make test-flask       # Flask mobile_ws (>=70%) & webhook_mock (>=90%) Pytest suites
make test-frontend    # Vitest unit tests for frontend API client & components
make validate-envs    # Validate base, dev, test, staging, and prod Compose configs
make e2e              # Playwright Chromium E2E across Customer & Staff SPAs
make backup-db        # Compressed PostgreSQL backup with SHA-256 checksum & retention rotation
make benchmark        # HTTP concurrency latency & RPS benchmark (or k6 run loadtest/k6_smoke.js)
```

### Benchmark Snapshot (Docker Compose · 3 Gunicorn Workers · Concurrency = 16 · 0% Errors)

| Endpoint | Throughput (RPS) | p50 | p95 | p99 |
| :--- | :---: | :---: | :---: | :---: |
| `GET /api/v1/fleet/airports/` | **276.4** | 56.1 ms | **64.0 ms** | 65.9 ms |
| `GET /api/v1/health/live/` | **227.4** | 29.8 ms | 474.6 ms | 502.5 ms |
| `GET /api/v1/flights/search/` | **52.8** | 290.5 ms | **373.8 ms** | 413.5 ms |

## License

MIT — see [LICENSE](LICENSE).
