#!/usr/bin/env bash
# =============================================================================
# DjangoAir ERP — First-Boot Let's Encrypt TLS Bootstrap & Auto-Renewal Setup
#
# Usage:
#   sudo ./scripts/init_tls_certbot.sh <domain> <admin_email>
#
# Example:
#   sudo ./scripts/init_tls_certbot.sh djangoair-erp.duckdns.org you@example.com
#
# Notes:
#   - Copies dereferenced fullchain.pem & privkey.pem into /opt/djangoair/certs/
#     so Docker bind-mounts never break on Let's Encrypt relative symlinks.
#   - Installs Certbot pre/post/deploy hooks so automatic systemd renewals work
#     hands-free and reload Nginx immediately.
# =============================================================================
set -euo pipefail

if [ "${EUID}" -ne 0 ]; then
  echo "ERROR: Please run as root (e.g. sudo ./scripts/init_tls_certbot.sh <domain> <email>)" >&2
  exit 1
fi

if [ "$#" -lt 2 ]; then
  echo "Usage: sudo $0 <domain> <admin_email>" >&2
  exit 1
fi

DOMAIN="$1"
EMAIL="$2"
APP_DIR="${APP_DIR:-/opt/djangoair}"
DEPLOY_USER="${DEPLOY_USER:-deploy}"
CERTS_DIR="${APP_DIR}/certs"

sync_certs() {
  local live_dir="/etc/letsencrypt/live/${DOMAIN}"
  if [ ! -f "${live_dir}/fullchain.pem" ] || [ ! -f "${live_dir}/privkey.pem" ]; then
    echo "ERROR: Expected certificates not found in ${live_dir}" >&2
    exit 1
  fi
  install -d -m 0750 -o "${DEPLOY_USER}" -g "${DEPLOY_USER}" "${CERTS_DIR}"
  # Dereference Let's Encrypt symlinks so Nginx inside Docker reads real files
  install -m 0644 -o "${DEPLOY_USER}" -g "${DEPLOY_USER}" "${live_dir}/fullchain.pem" "${CERTS_DIR}/fullchain.pem"
  install -m 0600 -o "${DEPLOY_USER}" -g "${DEPLOY_USER}" "${live_dir}/privkey.pem" "${CERTS_DIR}/privkey.pem"
}

echo "==> Checking whether port 80 is temporarily held by a running Nginx container..."
NGINX_CONTAINER_ID=""
if command -v docker >/dev/null 2>&1; then
  NGINX_CONTAINER_ID="$(docker ps -q --filter 'publish=80' | head -n 1 || true)"
  if [ -n "${NGINX_CONTAINER_ID}" ]; then
    echo "    Temporarily stopping container ${NGINX_CONTAINER_ID} for ACME HTTP-01 challenge..."
    docker stop "${NGINX_CONTAINER_ID}" >/dev/null
  fi
fi

echo "==> Requesting Let's Encrypt TLS certificate for ${DOMAIN}..."
certbot certonly \
  --standalone \
  --preferred-challenges http \
  -d "${DOMAIN}" \
  --email "${EMAIL}" \
  --agree-tos \
  --non-interactive \
  --keep-until-expiring

echo "==> Installing dereferenced certificates into ${CERTS_DIR}..."
sync_certs

echo "==> Installing automated Certbot renewal hooks..."
install -d -m 0755 /etc/letsencrypt/renewal-hooks/pre /etc/letsencrypt/renewal-hooks/post /etc/letsencrypt/renewal-hooks/deploy

cat > /etc/letsencrypt/renewal-hooks/pre/stop-djangoair-nginx.sh <<EOF
#!/usr/bin/env bash
set -euo pipefail
if command -v docker >/dev/null 2>&1 && [ -f "${APP_DIR}/.env.prod" ]; then
  cd "${APP_DIR}"
  docker compose --env-file .env.prod -f docker-compose.yml -f docker-compose.prod.yml stop nginx >/dev/null 2>&1 || true
fi
EOF
chmod 0755 /etc/letsencrypt/renewal-hooks/pre/stop-djangoair-nginx.sh

cat > /etc/letsencrypt/renewal-hooks/deploy/reload-djangoair-nginx.sh <<EOF
#!/usr/bin/env bash
set -euo pipefail
install -d -m 0750 -o "${DEPLOY_USER}" -g "${DEPLOY_USER}" "${CERTS_DIR}"
install -m 0644 -o "${DEPLOY_USER}" -g "${DEPLOY_USER}" "/etc/letsencrypt/live/${DOMAIN}/fullchain.pem" "${CERTS_DIR}/fullchain.pem"
install -m 0600 -o "${DEPLOY_USER}" -g "${DEPLOY_USER}" "/etc/letsencrypt/live/${DOMAIN}/privkey.pem" "${CERTS_DIR}/privkey.pem"
EOF
chmod 0755 /etc/letsencrypt/renewal-hooks/deploy/reload-djangoair-nginx.sh

cat > /etc/letsencrypt/renewal-hooks/post/start-djangoair-nginx.sh <<EOF
#!/usr/bin/env bash
set -euo pipefail
if command -v docker >/dev/null 2>&1 && [ -f "${APP_DIR}/.env.prod" ]; then
  cd "${APP_DIR}"
  docker compose --env-file .env.prod -f docker-compose.yml -f docker-compose.prod.yml start nginx >/dev/null 2>&1 || true
fi
EOF
chmod 0755 /etc/letsencrypt/renewal-hooks/post/start-djangoair-nginx.sh

if [ -n "${NGINX_CONTAINER_ID}" ]; then
  echo "==> Restarting previously running Nginx container..."
  docker start "${NGINX_CONTAINER_ID}" >/dev/null || true
fi

echo "==> Verifying Certbot systemd renewal timer..."
systemctl is-enabled certbot.timer >/dev/null 2>&1 || systemctl enable --now certbot.timer || true

echo ""
echo "TLS certificate issued and ready at ${CERTS_DIR}!"
echo "Next step: cd ${APP_DIR} && ./scripts/deploy_prod.sh"
