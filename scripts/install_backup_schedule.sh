#!/usr/bin/env bash
# =============================================================================
# DjangoAir ERP — Install Daily 03:00 UTC PostgreSQL Backup Schedule
#
# Idempotently installs a systemd timer (djangoair-backup.timer) running
# scripts/run_daily_backup.sh every day at 03:00 UTC (0 MB idle container RAM).
# Falls back to /etc/cron.d/djangoair-backup if systemd is unavailable.
#
# Usage:
#   sudo ./scripts/install_backup_schedule.sh
# =============================================================================
set -euo pipefail

if [ "${EUID}" -ne 0 ]; then
  echo "ERROR: Please run as root (e.g. sudo ./scripts/install_backup_schedule.sh)" >&2
  exit 1
fi

APP_DIR="${APP_DIR:-/opt/djangoair}"
DEPLOY_USER="${DEPLOY_USER:-deploy}"
BACKUP_SCRIPT="${APP_DIR}/scripts/run_daily_backup.sh"

if [ ! -f "${BACKUP_SCRIPT}" ]; then
  echo "ERROR: ${BACKUP_SCRIPT} not found." >&2
  exit 1
fi
chmod +x "${BACKUP_SCRIPT}" "${APP_DIR}/scripts/backup_postgres.sh" "${APP_DIR}/scripts/restore_postgres.sh"

if command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]; then
  echo "==> Installing systemd unit & daily 03:00 UTC timer (djangoair-backup.timer)..."
  cat > /etc/systemd/system/djangoair-backup.service <<EOF
[Unit]
Description=DjangoAir ERP Daily PostgreSQL Backup (One-Shot + Optional S3 Sync)
After=docker.service network-online.target
Requires=docker.service

[Service]
Type=oneshot
User=${DEPLOY_USER}
Group=${DEPLOY_USER}
WorkingDirectory=${APP_DIR}
ExecStart=${BACKUP_SCRIPT}
StandardOutput=journal
StandardError=journal
EOF

  cat > /etc/systemd/system/djangoair-backup.timer <<EOF
[Unit]
Description=Run DjangoAir ERP PostgreSQL Backup Daily at 03:00 UTC

[Timer]
OnCalendar=*-*-* 03:00:00 UTC
RandomizedDelaySec=120
Persistent=true
Unit=djangoair-backup.service

[Install]
WantedBy=timers.target
EOF

  systemctl daemon-reload
  systemctl enable --now djangoair-backup.timer
  rm -f /etc/cron.d/djangoair-backup
  echo "==> Installed! Verify with: systemctl list-timers djangoair-backup.timer"
  echo "    Test immediately with: sudo systemctl start djangoair-backup.service"
else
  echo "==> systemd not active; installing /etc/cron.d/djangoair-backup (03:00 UTC daily)..."
  cat > /etc/cron.d/djangoair-backup <<EOF
SHELL=/bin/bash
PATH=/usr/local/sbin:/usr/local/bin:/sbin:/bin:/usr/sbin:/usr/bin
CRON_TZ=UTC
0 3 * * * ${DEPLOY_USER} cd ${APP_DIR} && ${BACKUP_SCRIPT} >> /var/log/djangoair-backup.log 2>&1
EOF
  chmod 0644 /etc/cron.d/djangoair-backup
  echo "==> Cron schedule installed at /etc/cron.d/djangoair-backup."
fi
