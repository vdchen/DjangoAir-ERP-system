#!/usr/bin/env bash
# =============================================================================
# DjangoAir ERP — Idempotent Production Release & Rollout Script
#
# Usage (manual or invoked by GitHub Actions CD over SSH):
#   ./scripts/deploy_prod.sh
#   IMAGE_TAG=v1.2.0 ./scripts/deploy_prod.sh
#   ENABLE_OBSERVABILITY=true ./scripts/deploy_prod.sh
#
# Expects:
#   - .env.prod in the repository root (copied & configured from .env.prod.example)
#   - TLS certs in ${TLS_CERT_DIR:-./certs}/{fullchain.pem,privkey.pem}
# =============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${APP_DIR}"

ENV_FILE="${ENV_FILE:-.env.prod}"
if [ ! -f "${ENV_FILE}" ]; then
  echo "ERROR: ${APP_DIR}/${ENV_FILE} not found. Copy .env.prod.example to .env.prod and fill in your secrets." >&2
  exit 1
fi

# Capture CLI/CI overrides before sourcing .env.prod
CLI_IMAGE_TAG="${IMAGE_TAG:-}"
CLI_ENABLE_OBSERVABILITY="${ENABLE_OBSERVABILITY:-}"

set -a
# shellcheck disable=SC1090
. "${APP_DIR}/${ENV_FILE}"
set +a

export ENV_FILE="${ENV_FILE}"
if [ -n "${CLI_IMAGE_TAG}" ]; then
  export IMAGE_TAG="${CLI_IMAGE_TAG}"
fi
if [ -n "${CLI_ENABLE_OBSERVABILITY}" ]; then
  export ENABLE_OBSERVABILITY="${CLI_ENABLE_OBSERVABILITY}"
fi

IMAGE_TAG="${IMAGE_TAG:-latest}"
ENABLE_OBSERVABILITY="${ENABLE_OBSERVABILITY:-false}"
TLS_CERT_DIR="${TLS_CERT_DIR:-./certs}"
DOMAIN_NAME="${DOMAIN_NAME:-}"

# Guard against deploying with placeholder secrets
for required_var in DJANGO_SECRET_KEY POSTGRES_PASSWORD; do
  val="${!required_var:-}"
  if [ -z "${val}" ] || [[ "${val}" == CHANGE_ME* ]]; then
    echo "ERROR: ${required_var} is missing or still set to a CHANGE_ME placeholder in ${ENV_FILE}." >&2
    exit 1
  fi
done

if [ ! -f "${TLS_CERT_DIR}/fullchain.pem" ] || [ ! -f "${TLS_CERT_DIR}/privkey.pem" ]; then
  echo "ERROR: TLS certificates missing in ${TLS_CERT_DIR}. Run scripts/init_tls_certbot.sh first." >&2
  exit 1
fi

COMPOSE_ARGS=(
  --env-file "${ENV_FILE}"
  -f docker-compose.yml
  -f docker-compose.prod.yml
  --profile backups
)
if [ "${ENABLE_OBSERVABILITY}" = "true" ] || [ "${ENABLE_OBSERVABILITY}" = "1" ]; then
  COMPOSE_ARGS+=(--profile observability)
fi

echo "==> [1/4] Pulling GHCR images (IMAGE_TAG=${IMAGE_TAG}, observability=${ENABLE_OBSERVABILITY})..."
docker compose "${COMPOSE_ARGS[@]}" pull

echo "==> [2/4] Starting data, backend, Celery, mock, and backup services..."
UPSTREAM_SERVICES=(
  postgres
  redis
  backend
  celery_worker
  celery_beat
  mobile_ws
  webhook_mock
  postgres_backup
)
if [ "${ENABLE_OBSERVABILITY}" = "true" ] || [ "${ENABLE_OBSERVABILITY}" = "1" ]; then
  UPSTREAM_SERVICES+=(prometheus grafana)
fi

docker compose "${COMPOSE_ARGS[@]}" up -d --remove-orphans --wait "${UPSTREAM_SERVICES[@]}"

echo "==> [3/4] Starting TLS-terminating Nginx reverse proxy..."
docker compose "${COMPOSE_ARGS[@]}" up -d --remove-orphans nginx

echo "==> [4/4] Verifying live readiness health check..."
HEALTH_URL="http://127.0.0.1/api/v1/health/ready/"
CURL_FLAGS=(-fsS)
if [ -n "${DOMAIN_NAME}" ]; then
  HEALTH_URL="https://${DOMAIN_NAME}/api/v1/health/ready/"
else
  CURL_FLAGS=(-fsSk -H "X-Forwarded-Proto: https")
  HEALTH_URL="https://127.0.0.1/api/v1/health/ready/"
fi

READY="false"
for attempt in $(seq 1 15); do
  if curl "${CURL_FLAGS[@]}" "${HEALTH_URL}" >/dev/null 2>&1; then
    READY="true"
    break
  fi
  echo "    Waiting for ${HEALTH_URL} (${attempt}/15)..."
  sleep 2
done

if [ "${READY}" != "true" ]; then
  echo "ERROR: Readiness check failed for ${HEALTH_URL}" >&2
  docker compose "${COMPOSE_ARGS[@]}" ps
  exit 1
fi

echo "==> Pruning unused dangling Docker images..."
docker image prune -f >/dev/null || true

echo ""
echo "Deployment successful! (${HEALTH_URL} returned HTTP 200)"
docker compose "${COMPOSE_ARGS[@]}" ps
