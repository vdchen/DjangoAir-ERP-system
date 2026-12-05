#!/usr/bin/env bash
# Automated compressed PostgreSQL backup with relative SHA-256 checksum,
# retention rotation, optional AWS S3 SSE sync, and Prometheus status metrics.
set -euo pipefail

BACKUP_DIR="${BACKUP_DIR:-./backups/postgres}"
RETENTION_DAYS="${BACKUP_RETENTION_DAYS:-14}"
PGHOST="${POSTGRES_HOST:-postgres}"
PGPORT="${POSTGRES_PORT:-5432}"
PGDATABASE="${POSTGRES_DB:-djangoair}"
PGUSER="${POSTGRES_USER:-djangoair}"
BACKUP_S3_URI="${BACKUP_S3_URI:-}"

if [ -z "${POSTGRES_PASSWORD:-}" ]; then
  echo "[backup] ERROR: POSTGRES_PASSWORD must be explicitly set." >&2
  exit 1
fi
export PGPASSWORD="${POSTGRES_PASSWORD}"

mkdir -p "${BACKUP_DIR}"
TIMESTAMP="$(date -u +%Y%m%dT%H%M%SZ)"
DUMP_BASENAME="${PGDATABASE}_${TIMESTAMP}.dump"
OUT_FILE="${BACKUP_DIR}/${DUMP_BASENAME}"
STATUS_FILE="${BACKUP_DIR}/.last_backup_status"
PROM_FILE="${BACKUP_DIR}/backup_metrics.prom"

record_status() {
  local ok="$1"
  local msg="$2"
  local epoch
  epoch="$(date -u +%s)"
  printf 'status=%s\ntimestamp=%s\nfile=%s\nmessage=%s\n' "${ok}" "${TIMESTAMP}" "${DUMP_BASENAME}" "${msg}" > "${STATUS_FILE}"
  cat > "${PROM_FILE}.tmp" <<EOF
# HELP djangoair_last_backup_timestamp_seconds Unix timestamp of the last PostgreSQL backup attempt
# TYPE djangoair_last_backup_timestamp_seconds gauge
djangoair_last_backup_timestamp_seconds ${epoch}
# HELP djangoair_last_backup_success 1 if the last PostgreSQL backup succeeded, 0 otherwise
# TYPE djangoair_last_backup_success gauge
djangoair_last_backup_success ${ok}
EOF
  mv "${PROM_FILE}.tmp" "${PROM_FILE}"
}

on_error() {
  local exit_code=$?
  echo "[backup] ERROR: PostgreSQL backup failed (exit ${exit_code})." >&2
  rm -f "${OUT_FILE}" "${OUT_FILE}.sha256"
  record_status 0 "backup_failed_exit_${exit_code}" || true
  exit "${exit_code}"
}
trap on_error ERR

echo "[backup] Starting pg_dump of ${PGDATABASE}@${PGHOST}:${PGPORT} -> ${OUT_FILE}"
pg_dump \
  --host="${PGHOST}" \
  --port="${PGPORT}" \
  --username="${PGUSER}" \
  --dbname="${PGDATABASE}" \
  --format=custom \
  --compress=9 \
  --no-owner \
  --no-acl \
  --file="${OUT_FILE}"

# Write relative basename checksum so host and container restores both verify cleanly
(
  cd "${BACKUP_DIR}"
  sha256sum "${DUMP_BASENAME}" > "${DUMP_BASENAME}.sha256"
)
SIZE_HUMAN="$(du -h "${OUT_FILE}" | cut -f1)"
echo "[backup] Completed ${SIZE_HUMAN} with relative SHA-256 checksum."

if [ -n "${BACKUP_S3_URI}" ]; then
  if command -v aws >/dev/null 2>&1; then
    S3_DEST="${BACKUP_S3_URI%/}"
    echo "[backup] Uploading ${DUMP_BASENAME} and checksum to ${S3_DEST}/ (SSE-S3 AES256)..."
    aws s3 cp "${OUT_FILE}" "${S3_DEST}/${DUMP_BASENAME}" --sse AES256 --only-show-errors
    aws s3 cp "${OUT_FILE}.sha256" "${S3_DEST}/${DUMP_BASENAME}.sha256" --sse AES256 --only-show-errors
    echo "[backup] S3 offsite upload completed."
  else
    echo "[backup] NOTE: BACKUP_S3_URI is set; aws CLI not present in this container (handled by host run_daily_backup.sh)."
  fi
fi

echo "[backup] Pruning backups older than ${RETENTION_DAYS} days in ${BACKUP_DIR}"
find "${BACKUP_DIR}" -type f \( -name "*.dump" -o -name "*.dump.sha256" \) -mtime +"${RETENTION_DAYS}" -delete

record_status 1 "ok_${SIZE_HUMAN}"
echo "[backup] Done."
