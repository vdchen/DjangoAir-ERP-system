# Enterprise Multi-Environment Architecture & Branch Promotion

DjangoAir isolates runtime behavior, secrets, container images, and deployment safety across **four dedicated environments**: `test`, `dev`, `staging`, and `prod` (`main`).

## 1. Branch Promotion & Release Pipeline

```mermaid
flowchart LR
    Feature["feat/* or hardening/* branch"] -->|"PR + CI Gate"| Dev["dev branch -> CI Gate -> GHCR :dev"]
    Dev -->|"PR + CI Gate"| Staging["staging branch -> CI Gate -> GHCR :staging"]
    Staging -->|"PR + CI Gate + Review"| Main["main branch / v*.*.* tag -> CI Gate -> GHCR :sha / :semver -> Production EC2"]
```

## 2. Environment Matrix

| Attribute | `test` | `dev` | `staging` | `prod` (`main`) |
| :--- | :--- | :--- | :--- | :--- |
| **Django Settings** | `config.settings.test` | `config.settings.dev` | `config.settings.staging` | `config.settings.prod` |
| **Compose Override** | `docker-compose.test.yml` | `docker-compose.dev.yml` | `docker-compose.staging.yml` | `docker-compose.prod.yml` |
| **Env Template** | `.env.test.example` | `.env.dev.example` | `.env.staging.example` | `.env.prod.example` |
| **`DEBUG`** | `False` | `True` | `False` | `False` |
| **Cache & Broker Redis** | Real Redis (`USE_REDIS_FOR_TESTS=1`) or LocMem | `redis` (local) | Password-protected `redis` + `redis_cache` | Split password-protected `redis` (AOF `noeviction`) + `redis_cache` (`allkeys-lru`) |
| **Payment Provider** | `emulated` | `emulated` / `stripe` | `stripe` (or test keys) | **Strict `stripe` only** (fail-fast in `prod.py`) |
| **Swagger UI (`/api/v1/docs/`)** | Open (tests) | Open (dev) | Admin-gated (`ENABLE_API_DOCS=1`) | Self-hosted WhiteNoise sidecar, **Admin-gated** (`IsAdminUser`) |
| **Demo Data Seeding** | In test fixtures | Automatic on startup | **Disabled** (manual CLI only) | **Disabled** (`APP_ENV=prod`) |
| **Database Storage & Backups** | Ephemeral `tmpfs` | Named Docker volume | Persistent volume | Persistent volume + daily `03:00 UTC` one-shot backup + optional S3 SSE |
| **Container Images** | Local build | Local build + bind mounts | `ghcr.io/.../<svc>:staging` + `sha-<7>` | Immutable `ghcr.io/.../<svc>:sha-<7>` / `:vX.Y.Z` |
| **Security Headers** | Relaxed | Relaxed | HSTS (1h), Secure Cookies, Proxy SSL | HSTS Preload (1y), Strict CSP (zero `'unsafe-inline'` scripts), Stripe Elements allowlist |
| **Health Probes** | `/api/v1/health/{live,ready}/` | `/api/v1/health/{live,ready}/` | `/api/v1/health/{live,ready}/` | `/api/v1/health/{live,ready}/` |

## 3. Running Each Environment Locally

```bash
# Development (bind-mounted live reload, Mailpit :8025, exposed Postgres/Redis)
make up-dev

# Isolated Test Suite (ephemeral tmpfs PostgreSQL 16 + real Redis 7 + >=90% honest coverage)
make test-env

# Staging Preview (production-like settings, celery_beat included, resource limits)
cp .env.staging.example .env.staging
ENV_FILE=.env.staging docker compose -f docker-compose.yml -f docker-compose.staging.yml up -d

# Production (pinned immutable GHCR release tag + automatic rollback via deploy_prod.sh)
cp .env.prod.example .env.prod
IMAGE_TAG=v1.3.0 ./scripts/deploy_prod.sh

# Validate all 5 Compose configurations at once
make validate-envs
```

## 4. Enterprise CI/CD & Repository Governance

- **CI-Gated CD (`.github/workflows/cd.yml` → `ci.yml` via `workflow_call`)**: Production and staging image builds/deployments NEVER execute in parallel with CI. The `ci-gate` job must pass completely (Ruff, Mypy with `django-stubs`/`drf-stubs`, Bandit SAST, AST migration safety gate, real Postgres 16 + real Redis 7 Pytest with honest `>=90%` coverage excluding migrations, 26-case Copilot eval gate, `mobile_ws` >=85% & `webhook_mock` >=90% tests, Frontend Vitest + zero-demo-creds prod bundle check, Playwright E2E, and **blocking Trivy `CRITICAL,HIGH` CVE scans** across all 4 images) before GHCR pushes or SSH deployment begin.
- **Immutable Tags & Automatic Rollback**: CD publishes both mutable environment tags and immutable `sha-<7>` / `vX.Y.Z` release tags. `scripts/deploy_prod.sh` validates required v1.3 secrets pre-flight, runs migrations in a single isolated one-shot container, records `.last_good_image_tag`, and automatically rolls back on health-check failure.
- **Pinned SSH Host Verification**: Automated EC2 deploys use `StrictHostKeyChecking=yes` against the `DEPLOY_SSH_KNOWN_HOSTS` secret (eliminating TOFU MITM risks).
- **Dependabot Policy (`.github/dependabot.yml`)**: Weekly grouped dependency PRs target `dev` across `backend/`, `services/mobile_ws/`, `services/webhook_mock/`, `frontend/`, `e2e/`, Dockerfiles, and GitHub Actions, respecting Python 3.12, Node 22 LTS, and Django 5.2 LTS baselines.
