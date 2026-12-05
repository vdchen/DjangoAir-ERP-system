# DjangoAir ERP — Prioritized Development Roadmap

## Iteration 1 — MVP & Priority Core (Completed)
- [x] Architecture analysis, UML class/state/sequence diagrams, API specs, and roadmap docs
- [x] Repository hygiene (`.gitignore`, `.editorconfig`, `LICENSE`, `CONTRIBUTING.md`, PR template, `Makefile`, `README.md`)
- [x] Multi-service Docker Compose stack (PostgreSQL 16, Redis 7, Django 5, Celery 5, Flask Mobile WS, Flask Webhook Mock, Mailpit, Nginx)
- [x] Split environment settings structure (`config/settings/{base,dev,test,staging,prod}.py`)
- [x] `accounts`: Email `User`, `CustomerProfile`, strict hierarchical Staff RBAC (`Gate Manager` < `Check-in Manager` < `Supervisor`), JWT auth
- [x] `fleet` & `flights`: `Airport`, `Airplane`, `SeatType`, `AirplaneSeatConfig`, `Flight`, `Option`, availability engine, `seed_demo_data`
- [x] `bookings`: Transactional seat locking, `Booking`, `Passenger`, `Ticket` (`ticket_code`), `TicketOption`, `Discount`, Personal Cabinet online check-in, Check-in Manager counter check-in + options + luggage fee, Gate Manager boarding
- [x] `payments`: Pluggable `EmulatedGatewayProvider` & `StripeGatewayProvider`, invoices, balance top-ups & cancellation refunds
- [x] `notifications`: Celery async emails for tickets, itemized bill/invoice, signed one-time Personal Cabinet password-setup links, and flight cancellations
- [x] `integrations` + Flask Companion Services: Redis Pub/Sub -> Flask-SocketIO Mobile WebSocket API + Celery HMAC-SHA256 -> Flask Webhook Mock
- [x] Two independent Webpack 5 + Vue 3 + Bootstrap 5 SPAs (`/` Customer UI & `/staff/` Staff UI)

## Iteration 2 — Optional Features & Developer Experience (Completed)
- [x] **Social Login via Google OAuth2**: `SocialAccount` model, `/api/v1/auth/google/` local JWKS ID-token verification + explicit `/api/v1/auth/google/link/` + guarded dev mock
- [x] Printable PDF QR boarding passes (cached in Redis) & itemized PDF invoices downloadable via API/SPA (signed `access_token` for guests) and attached automatically to Celery confirmation emails
- [x] Playwright end-to-end browser test suite (`e2e/`) covering Customer booking/payment/PDFs, Google OAuth2/Personal Cabinet, AI Copilot, GDPR, Swagger/mocks, and Staff RBAC hierarchy in CI
- [x] CD Pipeline (`.github/workflows/cd.yml`) building and publishing immutable versioned Docker images to GHCR

## Iteration 3 — Enterprise Multi-Environment Setup (`test`, `dev`, `staging`, `main`/`prod`) (Completed)
- [x] Dedicated Compose overrides: `docker-compose.dev.yml`, `docker-compose.test.yml`, `docker-compose.staging.yml`, `docker-compose.prod.yml`
- [x] Scoped environment templates: `.env.dev.example`, `.env.test.example`, `.env.staging.example`, `.env.prod.example`
- [x] Hardened non-root containers, `config/settings/staging.py`, Kubernetes-style `/health/live/` & `/health/ready/` probes, `bandit` SAST + `check --deploy` in CI
- [x] Branch promotion workflow (`feat/*` -> `dev` -> `staging` -> `main`) & CI-gated GHCR CD pipeline documented in [docs/ENVIRONMENTS.md](ENVIRONMENTS.md)

## Iteration 4 — Enterprise ERP, AI Copilot & SRE Observability (Completed — `v1.2.0`)
- [x] **Distributed Systems Reliability**: Actor-scoped atomic `Idempotency-Key` deduplication on booking/payment/top-up APIs, Transactional Outbox (`OutboxEvent`) + `transaction.on_commit` Celery relay + orphan recovery + Dead-Letter Queue (DLQ) Supervisor replay, webhook `X-DjangoAir-Timestamp` 300s replay-window protection
- [x] **Extended Airline ERP & GDPR**: Crew scheduling (type-rating + 10h rest), Aircraft Maintenance & AOG grounding guards, Frequent-Flyer SkyMiles loyalty tiers, GDPR Art. 15/17/20 export & full audit-safe anonymization
- [x] **AI-Native Airline Disruption & Rebooking Copilot**: Policy RAG + Pydantic v2 structured outputs + server-authoritative pricing/waiver guardrails + human-in-the-loop confirmation + 26-case automated eval gate (`run_copilot_evals`)
- [x] **SRE-Grade Observability**: Structured JSON logging with `X-Request-ID`, Prometheus multiprocess `/api/v1/metrics/`, OpenTelemetry opt-in OTLP tracing, PII-scrubbed Sentry, Grafana 11.5 dashboards
- [x] **Live AWS Cloud Deployment**: Production AWS EC2 `t3.small` + DuckDNS + Let's Encrypt TLS 1.3 runbook ([docs/DEPLOYMENT_AWS.md](DEPLOYMENT_AWS.md))

## Iteration 5 — Production Security Hardening & Concurrency Integrity (Completed — `v1.3.0`)
- [x] **Zero-Trust Security Remediations (`C-1`–`C-5`, `H-1`–`H-7`, `M-1`–`M-6`)**:
  - Stripe Elements PCI-DSS SAQ-A checkout + 3-phase lock-free payments + hardened Stripe webhook state machine
  - Paid-only & single-use AI Copilot rebooking with Q4 balance debit-back, prompt-injection tool lockdown, and explicit GDPR `AI_COPILOT_PROCESSING` consent
  - Outbound webhook SSRF & DNS-rebinding protection (`apps/integrations/ssrf.py`), fail-closed `IsAuthenticated` DRF default, signed guest `access_token`, 15m/7d rotating blacklisted JWTs + logout/password-reset/change
  - Self-hosted admin-gated Swagger UI (`drf-spectacular-sidecar` + WhiteNoise + Nginx `/static/`, zero `'unsafe-inline'` CSP)
  - Hardened in-place `mobile_ws` & `webhook_mock` (PyJWT auth, supervisor-only feeds, PII redaction, XSS-free external JS)
- [x] **PostgreSQL 16 Concurrency & Split Redis Isolation**: `of=("self",)` row locks + canonical lock hierarchy, DB `CheckConstraint` & partial `UniqueConstraint` zero-downtime migrations, split password-protected `redis` (broker/AOF) + `redis_cache` (LRU cache/holds), real Postgres/Redis concurrency test suite, transport-agnostic domain services (`DomainError`), strict `mypy` (`django-stubs`/`drf-stubs`) with 0 errors
- [x] **Operational Excellence**: CI-gated CD with immutable `sha-<7>`/semver tags, pinned SSH `known_hosts`, automatic rollback in `deploy_prod.sh`, blocking Trivy CVE gates, zero-downtime `--webroot` Certbot renewal, and zero-idle `03:00 UTC` host-scheduled daily backups + optional S3 SSE sync
