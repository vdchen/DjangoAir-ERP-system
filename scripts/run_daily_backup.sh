#!/usr/bin/env bash
# =============================================================================
# DjangoAir ERP — One-Shot Daily Backup Runner (invoked at 03:00 UTC by systemd/cron)
#
# Runs the one-shot postgres_backup container (0 MB idle RAM between runs) and
# optionally syncs the newest dump + SHA-256 checksum to AWS S3 with SSE-S3.
# =============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${APP_DIR}"

export ENV_FILE="${ENV_FILE:-.env.prod}"
if [ ! -f "${ENV_FILE}" ]; then
  echo "[daily-backup] ERROR: ${APP_DIR}/${ENV_FILE} not found." >&2
  exit 1
fi

set -a
# shellcheck disable=SC1090
. "${APP_DIR}/${ENV_FILE}"
set +a

BACKUP_HOST_DIR="${BACKUP_HOST_DIR:-${APP_DIR}/backups/postgres}"
BACKUP_S3_URI="${BACKUP_S3_URI:-}"

echo "[daily-backup] $(date -u +%Y-%m-%dT%H:%M:%SZ) Starting scheduled PostgreSQL backup..."
docker compose \
  --env-file "${ENV_FILE}" \
  -f docker-compose.yml \
  -f docker-compose.prod.yml \
  --profile backups \
  run --rm --no-deps postgres_backup

if [ -n "${BACKUP_S3_URI}" ]; then
  if ! command -v aws >/dev/null 2>&1; then
    echo "[daily-backup] ERROR: BACKUP_S3_URI is configured (${BACKUP_S3_URI}), but 'aws' CLI is not installed on host." >&2
    exit 1
  fi
  LATEST_DUMP="$(ls -1t "${BACKUP_HOST_DIR}"/*.dump 2>/dev/null | head -n 1 || true)"
  if [ -z "${LATEST_DUMP}" ]; then
    echo "[daily-backup] ERROR: No .dump artifact found in ${BACKUP_HOST_DIR} after backup." >&2
    exit 1
  fi
  S3_DEST="${BACKUP_S3_URI%/}"
  DUMP_NAME="$(basename "${LATEST_DUMP}")"
  echo "[daily-backup] Uploading ${DUMP_NAME} + .sha256 to ${S3_DEST}/ (SSE AES256)..."
  aws s3 cp "${LATEST_DUMP}" "${S3_DEST}/${DUMP_NAME}" --sse AES256 --only-show-errors
  if [ -f "${LATEST_DUMP}.sha256" ]; then
    aws s3 cp "${LATEST_DUMP}.sha256" "${S3_DEST}/${DUMP_NAME}.sha256" --sse AES256 --only-show-errors
  fi
  echo "[daily-backup] Offsite S3 sync complete."
fi

echo "[daily-backup] Completed successfully."
