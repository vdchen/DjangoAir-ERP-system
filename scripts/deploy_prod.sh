#!/usr/bin/env bash
# =============================================================================
# DjangoAir ERP — Idempotent Production Release & Rollback Script (v1.3+)
#
# Usage (manual or invoked by GitHub Actions CD over SSH):
#   ./scripts/deploy_prod.sh
#   IMAGE_TAG=sha-abc1234 ./scripts/deploy_prod.sh
#   ENABLE_OBSERVABILITY=true ./scripts/deploy_prod.sh
#
# Features:
#   - Pre-flight validation of all mandatory v1.3 secrets (fail-fast before pull)
#   - Single-shot pre-rollout `manage.py migrate --noinput` (zero N-replica race)
#   - Keeps hardened mobile_ws & webhook_mock running; does NOT spawn always-on
#     postgres_backup daemon (handled at 03:00 UTC by host systemd timer / cron)
#   - Automatic rollback to .last_good_image_tag if readiness check fails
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
LAST_GOOD_FILE="${APP_DIR}/.last_good_image_tag"
PREVIOUS_GOOD_TAG=""
if [ -f "${LAST_GOOD_FILE}" ]; then
  PREVIOUS_GOOD_TAG="$(tr -d '[:space:]' < "${LAST_GOOD_FILE}")"
fi

# Guard against deploying with missing, default, or placeholder secrets
for required_var in \
  DJANGO_SECRET_KEY \
  POSTGRES_PASSWORD \
  REDIS_PASSWORD \
  WEBHOOK_DEFAULT_SECRET \
  FLASK_SECRET_KEY \
  STRIPE_SECRET_KEY \
  STRIPE_WEBHOOK_SECRET \
  STRIPE_PUBLISHABLE_KEY; do
  val="${!required_var:-}"
  if [ -z "${val}" ] || [[ "${val}" == CHANGE_ME* ]] || [[ "${val}" == djangoair-insecure* ]]; then
    echo "ERROR: ${required_var} is missing or still set to a placeholder in ${ENV_FILE}." >&2
    exit 1
  fi
done

if [ "${PAYMENT_PROVIDER:-emulated}" != "stripe" ]; then
  echo "ERROR: PAYMENT_PROVIDER must be 'stripe' in production (found '${PAYMENT_PROVIDER:-unset}')." >&2
  exit 1
fi

if [ ! -f "${TLS_CERT_DIR}/fullchain.pem" ] || [ ! -f "${TLS_CERT_DIR}/privkey.pem" ]; then
  echo "ERROR: TLS certificates missing in ${TLS_CERT_DIR}. Run scripts/init_tls_certbot.sh first." >&2
  exit 1
fi

COMPOSE_ARGS=(
  --env-file "${ENV_FILE}"
  -f docker-compose.yml
  -f docker-compose.prod.yml
)
if [ "${ENABLE_OBSERVABILITY}" = "true" ] || [ "${ENABLE_OBSERVABILITY}" = "1" ]; then
  COMPOSE_ARGS+=(--profile observability)
fi

DATA_SERVICES=(postgres redis redis_cache)
APP_SERVICES=(backend celery_worker celery_beat mobile_ws webhook_mock)
if [ "${ENABLE_OBSERVABILITY}" = "true" ] || [ "${ENABLE_OBSERVABILITY}" = "1" ]; then
  APP_SERVICES+=(prometheus grafana)
fi

check_readiness() {
  local health_url="https://127.0.0.1/api/v1/health/ready/"
  local curl_flags=(-fsSk -H "X-Forwarded-Proto: https")
  if [ -n "${DOMAIN_NAME}" ]; then
    health_url="https://${DOMAIN_NAME}/api/v1/health/ready/"
    curl_flags=(-fsS)
  fi
  for attempt in $(seq 1 15); do
    if curl "${curl_flags[@]}" "${health_url}" >/dev/null 2>&1; then
      return 0
    fi
    echo "    Waiting for ${health_url} (${attempt}/15)..."
    sleep 2
  done
  return 1
}

rollback_release() {
  if [ -n "${PREVIOUS_GOOD_TAG}" ] && [ "${PREVIOUS_GOOD_TAG}" != "${IMAGE_TAG}" ]; then
    echo "WARN: Readiness check failed for IMAGE_TAG=${IMAGE_TAG}; rolling back to ${PREVIOUS_GOOD_TAG}..." >&2
    export IMAGE_TAG="${PREVIOUS_GOOD_TAG}"
    docker compose "${COMPOSE_ARGS[@]}" pull "${APP_SERVICES[@]}" nginx || true
    docker compose "${COMPOSE_ARGS[@]}" up -d --remove-orphans --wait "${APP_SERVICES[@]}" || true
    docker compose "${COMPOSE_ARGS[@]}" up -d --remove-orphans nginx || true
    echo "WARN: Rollback to IMAGE_TAG=${PREVIOUS_GOOD_TAG} completed. Investigate logs before retrying." >&2
  else
    echo "ERROR: No distinct previous good tag recorded for automatic rollback." >&2
  fi
}

echo "==> [1/5] Pulling GHCR images (IMAGE_TAG=${IMAGE_TAG}, observability=${ENABLE_OBSERVABILITY})..."
docker compose "${COMPOSE_ARGS[@]}" pull "${DATA_SERVICES[@]}" "${APP_SERVICES[@]}" nginx

echo "==> [2/5] Starting PostgreSQL, Redis broker, and Redis LRU cache..."
docker compose "${COMPOSE_ARGS[@]}" up -d --wait "${DATA_SERVICES[@]}"

echo "==> [3/5] Running single-shot zero-downtime Django migrations..."
docker compose "${COMPOSE_ARGS[@]}" run --rm --no-deps backend python manage.py migrate --noinput

echo "==> [4/5] Starting backend, Celery, hardened mock services, and TLS Nginx..."
if ! docker compose "${COMPOSE_ARGS[@]}" up -d --remove-orphans --wait "${APP_SERVICES[@]}"; then
  echo "ERROR: Application services failed to become healthy during rollout." >&2
  docker compose "${COMPOSE_ARGS[@]}" ps
  rollback_release
  exit 1
fi
if ! docker compose "${COMPOSE_ARGS[@]}" up -d --remove-orphans nginx; then
  echo "ERROR: Nginx failed to start during rollout." >&2
  docker compose "${COMPOSE_ARGS[@]}" ps
  rollback_release
  exit 1
fi

echo "==> [5/5] Verifying live readiness health check..."
if ! check_readiness; then
  docker compose "${COMPOSE_ARGS[@]}" ps
  rollback_release
  exit 1
fi

printf '%s\n' "${IMAGE_TAG}" > "${LAST_GOOD_FILE}"

echo "==> Pruning unused dangling Docker images..."
docker image prune -f >/dev/null || true

echo ""
echo "Deployment successful! (IMAGE_TAG=${IMAGE_TAG} recorded in .last_good_image_tag)"
docker compose "${COMPOSE_ARGS[@]}" ps
