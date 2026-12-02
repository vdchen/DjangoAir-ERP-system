#!/usr/bin/env bash
# =============================================================================
# DjangoAir ERP — Zero-Downtime Let's Encrypt TLS Bootstrap & Auto-Renewal Setup
#
# Usage:
#   sudo ./scripts/init_tls_certbot.sh <domain> <admin_email>
#
# Example:
#   sudo ./scripts/init_tls_certbot.sh djangoair-erp.duckdns.org you@example.com
#
# Notes:
#   - Uses zero-downtime --webroot (-w /var/www/certbot) whenever Nginx is already
#     running on port 80; falls back to --standalone only on bare first-boot.
#   - Removes legacy pre/post nginx stop/start hooks that caused renewal outages.
#   - Copies dereferenced fullchain.pem & privkey.pem into /opt/djangoair/certs/
#     and sends `nginx -s reload` inside the running Nginx container.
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
WEBROOT_DIR="${CERTBOT_WEBROOT:-/var/www/certbot}"

install -d -m 0755 -o root -g root "${WEBROOT_DIR}"

sync_certs() {
  local live_dir="/etc/letsencrypt/live/${DOMAIN}"
  if [ ! -f "${live_dir}/fullchain.pem" ] || [ ! -f "${live_dir}/privkey.pem" ]; then
    echo "ERROR: Expected certificates not found in ${live_dir}" >&2
    exit 1
  fi
  install -d -m 0750 -o "${DEPLOY_USER}" -g "${DEPLOY_USER}" "${CERTS_DIR}"
  install -m 0644 -o "${DEPLOY_USER}" -g "${DEPLOY_USER}" "${live_dir}/fullchain.pem" "${CERTS_DIR}/fullchain.pem"
  install -m 0600 -o "${DEPLOY_USER}" -g "${DEPLOY_USER}" "${live_dir}/privkey.pem" "${CERTS_DIR}/privkey.pem"
}

NGINX_RUNNING="false"
if command -v docker >/dev/null 2>&1; then
  if [ -n "$(docker ps -q --filter 'publish=80' | head -n 1 || true)" ]; then
    NGINX_RUNNING="true"
  fi
fi

if [ "${NGINX_RUNNING}" = "true" ]; then
  echo "==> Nginx is running on port 80; using zero-downtime --webroot (${WEBROOT_DIR})..."
  certbot certonly \
    --webroot \
    -w "${WEBROOT_DIR}" \
    -d "${DOMAIN}" \
    --email "${EMAIL}" \
    --agree-tos \
    --non-interactive \
    --keep-until-expiring
else
  echo "==> First-boot (port 80 free); requesting initial cert with --standalone..."
  certbot certonly \
    --standalone \
    --preferred-challenges http \
    -d "${DOMAIN}" \
    --email "${EMAIL}" \
    --agree-tos \
    --non-interactive \
    --keep-until-expiring

  # Switch renewal config to webroot so future renewals never need to stop Nginx!
  RENEWAL_CONF="/etc/letsencrypt/renewal/${DOMAIN}.conf"
  if [ -f "${RENEWAL_CONF}" ]; then
    sed -i 's/^authenticator = standalone/authenticator = webroot/' "${RENEWAL_CONF}"
    if ! grep -q '^webroot_path' "${RENEWAL_CONF}"; then
      printf '\nwebroot_path = %s,\n[[webroot_map]]\n%s = %s\n' "${WEBROOT_DIR}" "${DOMAIN}" "${WEBROOT_DIR}" >> "${RENEWAL_CONF}"
    fi
  fi
fi

echo "==> Installing dereferenced certificates into ${CERTS_DIR}..."
sync_certs

echo "==> Removing legacy stop/start outage hooks and installing zero-downtime deploy reload hook..."
install -d -m 0755 /etc/letsencrypt/renewal-hooks/deploy
rm -f /etc/letsencrypt/renewal-hooks/pre/stop-djangoair-nginx.sh
rm -f /etc/letsencrypt/renewal-hooks/post/start-djangoair-nginx.sh

cat > /etc/letsencrypt/renewal-hooks/deploy/reload-djangoair-nginx.sh <<EOF
#!/usr/bin/env bash
set -euo pipefail
install -d -m 0750 -o "${DEPLOY_USER}" -g "${DEPLOY_USER}" "${CERTS_DIR}"
install -m 0644 -o "${DEPLOY_USER}" -g "${DEPLOY_USER}" "/etc/letsencrypt/live/${DOMAIN}/fullchain.pem" "${CERTS_DIR}/fullchain.pem"
install -m 0600 -o "${DEPLOY_USER}" -g "${DEPLOY_USER}" "/etc/letsencrypt/live/${DOMAIN}/privkey.pem" "${CERTS_DIR}/privkey.pem"
if command -v docker >/dev/null 2>&1 && [ -f "${APP_DIR}/.env.prod" ]; then
  cd "${APP_DIR}"
  docker compose --env-file .env.prod -f docker-compose.yml -f docker-compose.prod.yml exec -T nginx nginx -s reload >/dev/null 2>&1 || true
fi
EOF
chmod 0755 /etc/letsencrypt/renewal-hooks/deploy/reload-djangoair-nginx.sh

if [ "${NGINX_RUNNING}" = "true" ] && [ -f "${APP_DIR}/.env.prod" ]; then
  echo "==> Reloading Nginx gracefully with updated certificates..."
  (cd "${APP_DIR}" && docker compose --env-file .env.prod -f docker-compose.yml -f docker-compose.prod.yml exec -T nginx nginx -s reload) || true
fi

echo "==> Verifying Certbot systemd renewal timer..."
systemctl is-enabled certbot.timer >/dev/null 2>&1 || systemctl enable --now certbot.timer || true

echo ""
echo "Zero-downtime TLS certificates ready at ${CERTS_DIR}!"
echo "Next step: cd ${APP_DIR} && ./scripts/deploy_prod.sh"
