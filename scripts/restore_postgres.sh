#!/usr/bin/env bash
# Verified PostgreSQL restore script with SHA-256 integrity check and safety confirmation flag.
set -euo pipefail

if [[ $# -lt 2 ]] || [[ "$2" != "--confirm" ]]; then
  echo "Usage: $0 <path/to/backup.dump> --confirm"
  echo "Refusing to overwrite database without explicit --confirm flag."
  exit 1
fi

DUMP_FILE="$1"
if [[ ! -f "${DUMP_FILE}" ]]; then
  echo "[restore] Backup file not found: ${DUMP_FILE}" >&2
  exit 1
fi

if [[ -f "${DUMP_FILE}.sha256" ]]; then
  echo "[restore] Verifying SHA-256 checksum..."
  sha256sum -c "${DUMP_FILE}.sha256"
fi

PGHOST="${POSTGRES_HOST:-postgres}"
PGPORT="${POSTGRES_PORT:-5432}"
PGDATABASE="${POSTGRES_DB:-djangoair}"
PGUSER="${POSTGRES_USER:-djangoair}"
export PGPASSWORD="${POSTGRES_PASSWORD:-djangoair_secret}"

echo "[restore] Restoring ${DUMP_FILE} into ${PGDATABASE}@${PGHOST}:${PGPORT}..."
pg_restore \
  --host="${PGHOST}" \
  --port="${PGPORT}" \
  --username="${PGUSER}" \
  --dbname="${PGDATABASE}" \
  --clean \
  --if-exists \
  --no-owner \
  --no-acl \
  --single-transaction \
  "${DUMP_FILE}"

echo "[restore] Database restored successfully."
