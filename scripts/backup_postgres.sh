#!/usr/bin/env bash
# Automated compressed PostgreSQL backup with SHA-256 checksum & retention rotation.
set -euo pipefail

BACKUP_DIR="${BACKUP_DIR:-./backups/postgres}"
RETENTION_DAYS="${BACKUP_RETENTION_DAYS:-14}"
PGHOST="${POSTGRES_HOST:-postgres}"
PGPORT="${POSTGRES_PORT:-5432}"
PGDATABASE="${POSTGRES_DB:-djangoair}"
PGUSER="${POSTGRES_USER:-djangoair}"
export PGPASSWORD="${POSTGRES_PASSWORD:-djangoair_secret}"

mkdir -p "${BACKUP_DIR}"
TIMESTAMP="$(date -u +%Y%m%dT%H%M%SZ)"
OUT_FILE="${BACKUP_DIR}/${PGDATABASE}_${TIMESTAMP}.dump"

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

sha256sum "${OUT_FILE}" > "${OUT_FILE}.sha256"
echo "[backup] Completed $(du -h "${OUT_FILE}" | cut -f1) with SHA-256 checksum."

echo "[backup] Pruning backups older than ${RETENTION_DAYS} days in ${BACKUP_DIR}"
find "${BACKUP_DIR}" -type f \( -name "*.dump" -o -name "*.dump.sha256" \) -mtime +"${RETENTION_DAYS}" -delete
echo "[backup] Done."
