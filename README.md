# DjangoAir ERP System

**DjangoAir** is an enterprise containerized Airline Management ERP system uniting one-way & round-trip flight booking, an interactive cabin seat map with Redis TTL seat holds, pluggable payment gateways (Emulated + Stripe Sandbox/Webhooks), an **AI Disruption & Rebooking Copilot** (Policy RAG + Pydantic structured outputs + hallucination guardrails + 22-case CI eval gate), **GDPR Privacy & Data Governance** (Art. 15/17/20), **Frequent-Flyer Loyalty Miles & Tiers**, role-governed airport staff operations (**Crew Scheduling**, **Aircraft Maintenance & Grounded-Fleet Checks**, **Supervisor Revenue & Load-Factor Analytics**), Celery Beat automation, real-time Flask-SocketIO WebSockets, and HMAC-signed webhooks.

## Documentation
- [Architecture & Module Decomposition](docs/ARCHITECTURE.md)
- [Architecture Decision Records (ADRs)](docs/adr/README.md)
- [UML Class, State & Sequence Diagrams](docs/UML.md)
- [REST, WebSocket & Webhook API Contracts](docs/API.md)
- [Enterprise Multi-Environment & Branch Promotion Guide](docs/ENVIRONMENTS.md)
- [Prioritized Development Roadmap](docs/ROADMAP.md)
- [Contributing Guidelines](CONTRIBUTING.md)

## Tech Stack
| Layer | Technology |
| :--- | :--- |
| **Core ERP Backend** | Python 3.12, Django 5.2 LTS, Django REST Framework (`ScopedRateThrottle`), SimpleJWT, Pydantic v2, Stripe SDK, drf-spectacular, ReportLab, OpenTelemetry (OTLP HTTP), Sentry SDK (PII-scrubbed), Prometheus Client |
| **AI Copilot & Evals** | Pluggable `deterministic` / OpenAI (`json_schema` strict) / Gemini JSON orchestrator, TF-IDF Policy RAG, Grounding & Hallucination Guard, Human-in-the-Loop `RebookingProposal`, 22-case CI Eval Gate (`run_copilot_evals`) |
| **Extended Airline ERP & Compliance** | Crew & Pilot Scheduling (`apps.crew` — type ratings & 10h rest checks), Aircraft Maintenance & Grounded-Fleet Hard Guards (`apps.maintenance`), Frequent-Flyer Loyalty (`apps.loyalty`), GDPR Consent Ledger / DSAR Export / Audit-Safe Anonymization (`apps.privacy`), Supervisor SQL Analytics |
| **Mock Microservices** | Flask 3, Flask-SocketIO (`gevent`), HMAC-SHA256 + Replay-Window Webhook Verifier |
| **Database & Cache/Broker** | PostgreSQL 16 (with compressed SHA-256 backup/restore scripts & zero-downtime AST migration gate), Redis 7 (Celery Broker, Pub/Sub & Atomic TTL Seat Holds) |
| **Async Workers & Beat** | Celery 5 Worker + Celery Beat (15m unpaid booking TTL expiry, 24h departure reminders, exponential-backoff Outbox/Webhook retries, daily GDPR retention purge), Mailpit |
| **Independent Web Interfaces** | Webpack 5, Vue 3, Bootstrap 5 Aviation Design System (separate Customer `/` & Staff `/staff/` SPAs) |
| **Reverse Proxy, Observability & CI/CD** | Nginx (`nginx.conf` dev + hardened `nginx.prod.conf` TLS 1.3/HSTS/CSP/`limit_req`), Docker Compose (`observability` profile: Prometheus + provisioned Grafana 11.5 + Jaeger; `backups` profile), Pytest (96% cov), Vitest, Playwright E2E, `ruff`, `mypy`, `bandit`, Trivy, GitHub Actions + GHCR |

## Quickstart (Docker Compose)

```bash
cp .env.example .env
docker compose up -d --build

# Optional: launch Prometheus, provisioned Grafana dashboard & Jaeger tracing
make up-observability
```

On startup, the backend automatically runs PostgreSQL migrations and seeds demo airports, airplanes, one-way & return flights, options, discounts (`WELCOME10`, `FLY50`, `GOLD20`), crew roster, maintenance logs, Alice's Silver loyalty tier, staff accounts, and webhook subscriptions.

### Service URLs
| Interface / Service | URL |
| :--- | :--- |
| **Customer Web Interface** (Search, Interactive Seat Map, Payments, Personal Cabinet, Loyalty, AI Copilot, GDPR Privacy Center) | `http://localhost:8080/` |
| **Staff Web Interface** (Gate Manager, Check-in Manager, Supervisor Analytics, Crew Scheduling & Aircraft Maintenance) | `http://localhost:8080/staff/` |
| **Interactive OpenAPI / Swagger Docs** | `http://localhost:8080/api/v1/docs/` |
| **Prometheus Metrics Endpoint** | `http://localhost:8080/api/v1/metrics/` |
| **Flask Mobile WebSocket Mock Client** | `http://localhost:8080/mobile-mock/` |
| **Flask Third-Party Webhook Inspector** | `http://localhost:8080/mock-webhook/` |
| **Mailpit Email Inbox** (inspect tickets, PDF attachments & 24h reminders) | `http://localhost:8025/` |
| **Grafana Dashboard** (`--profile observability`, default `admin` / `djangoair_grafana`) | `http://localhost:3000/` |
| **Prometheus UI** (`--profile observability`) | `http://localhost:9090/` |
| **Jaeger Distributed Tracing UI** (`--profile observability`) | `http://localhost:16686/` |

## Seeded Demo Accounts & Test Cards

### Staff Hierarchy (Ascending Permissions)
| Level | Role | Email | Password | Capabilities |
| :---: | :--- | :--- | :--- | :--- |
| 1 | **Gate Manager** | `gate@djangoair.local` | `Gate123!` | Board checked-in passengers at gate using `ticket_code` (blocked if aircraft is `GROUNDED`) |
| 2 | **Check-in Manager** | `checkin@djangoair.local` | `Checkin123!` | Counter check-in, attach options, collect luggage fee, view crew & maintenance (+ L1) |
| 3 | **Supervisor** | `supervisor@djangoair.local` | `Supervisor123!` | Revenue & Load-Factor Analytics, Crew Scheduling, Aircraft Maintenance/Grounding, Flights, Staff, Options, Outbox DLQ Replay (+ L1 & L2) |

### Customer Demo Account & Promo Codes
- **Customer**: `alice@example.com` / `Customer123!` (pre-loaded with `$250.00` balance, `SILVER` SkyMiles tier with `4,500` miles, 1 upcoming flight, and 1 previous flight)
- **Google OAuth2 (Dev Mode)**: Click **Continue with Google** in Personal Cabinet (dev mock enabled in `dev`/`test`, strictly disabled in `staging`/`prod`)
- **Promo Codes**: `WELCOME10` (10% off), `FLY50` (`$50` off), `GOLD20` (20% off — requires `GOLD` loyalty tier or higher)

### Payment Gateway Test Cards (`PAYMENT_PROVIDER=emulated` or `stripe`)
| Card Number | Simulated Outcome |
| :--- | :--- |
| `4242 4242 4242 4242` | Approved (`SUCCEEDED`) |
| `4000 0000 0000 0002` | Declined by issuer (`HTTP 402`) |
| `4000 0000 0000 9995` | Insufficient funds (`HTTP 402`) |

## Performance Benchmarks (Docker Compose, 3 Gunicorn Workers, Concurrency = 16)

Measured via `make benchmark` (`200` requests/endpoint through Nginx -> Gunicorn -> PostgreSQL 16, `0%` error rate):

| Endpoint | Throughput (RPS) | p50 Latency | p95 Latency | p99 Latency | Errors |
| :--- | :---: | :---: | :---: | :---: | :---: |
| `GET /api/v1/fleet/airports/` | **276.4** | 56.1 ms | **64.0 ms** | 65.9 ms | 0 |
| `GET /api/v1/health/live/` | **227.4** | 29.8 ms | 474.6 ms | 502.5 ms | 0 |
| `GET /api/v1/flights/search/` | **52.8** | 290.5 ms | **373.8 ms** | 413.5 ms | 0 |

## Running Tests, Evals & Operations Checks

```bash
# Lint, static type checking, SAST security scan & zero-downtime migration safety gate
make lint
make typecheck
make security
make check-migrations

# Run isolated backend test environment (PostgreSQL + Redis + 90% coverage gate)
make test-env

# Run quantitative 22-case AI Copilot RAG, structured output & hallucination eval gate
make evals

# Run Flask microservice tests (with coverage gates) & frontend Vitest unit tests
make test-flask
make test-frontend

# Validate all 5 Docker Compose environment configs (base, dev, test, staging, prod)
make validate-envs

# Run Playwright Chromium E2E browser suite against running Docker stack
make e2e

# Automated compressed PostgreSQL backup (with SHA-256 checksum & retention rotation)
make backup-db
```

See [docs/ENVIRONMENTS.md](docs/ENVIRONMENTS.md) for the full `test` / `dev` / `staging` / `prod` (`main`) matrix, branch promotion workflow, and GHCR CD pipeline details.

## License
MIT — see [LICENSE](LICENSE).
