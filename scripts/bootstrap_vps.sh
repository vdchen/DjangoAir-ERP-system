#!/usr/bin/env bash
# =============================================================================
# DjangoAir ERP — Ubuntu 24.04 VPS Bootstrap Script (AWS EC2 / Lightsail / VPS)
#
# Run once on a fresh Ubuntu 24.04 LTS x86_64 server:
#   sudo bash scripts/bootstrap_vps.sh
#
# What it configures (idempotent):
#   1. Non-root `deploy` user inheriting existing SSH authorized_keys
#   2. 2 GB swapfile (/swapfile, vm.swappiness=10) for 2–4 GB instances
#   3. UFW firewall allowing ONLY SSH (22), HTTP (80), and HTTPS (443)
#   4. Official Docker Engine + Docker Compose v2 plugin + Certbot + git + curl
#   5. /opt/djangoair workspace, certs/, backups/postgres/, and /var/www/certbot
# =============================================================================
set -euo pipefail

if [ "${EUID}" -ne 0 ]; then
  echo "ERROR: Please run as root (e.g. sudo bash scripts/bootstrap_vps.sh)" >&2
  exit 1
fi

DEPLOY_USER="${DEPLOY_USER:-deploy}"
APP_DIR="${APP_DIR:-/opt/djangoair}"
REPO_URL="${REPO_URL:-https://github.com/vdchen/DjangoAir-ERP-system.git}"
REPO_BRANCH="${REPO_BRANCH:-main}"
SWAP_SIZE_MB="${SWAP_SIZE_MB:-2048}"

echo "==> [1/6] Updating base OS packages..."
export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y --no-install-recommends \
  ca-certificates \
  curl \
  git \
  gnupg \
  lsb-release \
  ufw \
  certbot

echo "==> [2/6] Installing official Docker Engine + Compose v2..."
if ! command -v docker >/dev/null 2>&1; then
  install -m 0755 -d /etc/apt/keyrings
  curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
  chmod a+r /etc/apt/keyrings/docker.asc
  # shellcheck disable=SC1091
  . /etc/os-release
  echo \
    "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu ${VERSION_CODENAME} stable" \
    > /etc/apt/sources.list.d/docker.list
  apt-get update -y
  apt-get install -y --no-install-recommends \
    docker-ce \
    docker-ce-cli \
    containerd.io \
    docker-buildx-plugin \
    docker-compose-plugin
  systemctl enable --now docker
else
  echo "    Docker already installed: $(docker --version)"
fi

echo "==> [3/6] Creating non-root '${DEPLOY_USER}' user and syncing SSH keys..."
if ! id -u "${DEPLOY_USER}" >/dev/null 2>&1; then
  useradd -m -s /bin/bash "${DEPLOY_USER}"
fi
usermod -aG docker "${DEPLOY_USER}"

install -d -m 0700 -o "${DEPLOY_USER}" -g "${DEPLOY_USER}" "/home/${DEPLOY_USER}/.ssh"
AUTH_KEYS_DEST="/home/${DEPLOY_USER}/.ssh/authorized_keys"
touch "${AUTH_KEYS_DEST}"
for candidate in /home/ubuntu/.ssh/authorized_keys /root/.ssh/authorized_keys; do
  if [ -f "${candidate}" ]; then
    cat "${candidate}" >> "${AUTH_KEYS_DEST}"
  fi
done
sort -u "${AUTH_KEYS_DEST}" -o "${AUTH_KEYS_DEST}"
chown "${DEPLOY_USER}:${DEPLOY_USER}" "${AUTH_KEYS_DEST}"
chmod 0600 "${AUTH_KEYS_DEST}"

cat > /etc/sudoers.d/djangoair-deploy <<EOF
${DEPLOY_USER} ALL=(root) NOPASSWD: /usr/bin/certbot
EOF
chmod 0440 /etc/sudoers.d/djangoair-deploy

echo "==> [4/6] Configuring ${SWAP_SIZE_MB} MB swapfile (safety net for 2 GiB t3.small)..."
if [ ! -f /swapfile ]; then
  fallocate -l "${SWAP_SIZE_MB}M" /swapfile || dd if=/dev/zero of=/swapfile bs=1M count="${SWAP_SIZE_MB}"
  chmod 0600 /swapfile
  mkswap /swapfile
  swapon /swapfile
  if ! grep -q '^/swapfile ' /etc/fstab; then
    echo '/swapfile none swap sw 0 0' >> /etc/fstab
  fi
else
  echo "    /swapfile already exists."
fi
sysctl -w vm.swappiness=10 >/dev/null
cat > /etc/sysctl.d/99-djangoair-swap.conf <<EOF
vm.swappiness=10
EOF

echo "==> [5/6] Configuring UFW firewall (allow 22, 80, 443 only)..."
ufw default deny incoming
ufw default allow outgoing
ufw allow 22/tcp comment 'SSH'
ufw allow 80/tcp comment 'HTTP / ACME HTTP-01'
ufw allow 443/tcp comment 'HTTPS TLS 1.3'
ufw --force enable

echo "==> [6/6] Preparing ${APP_DIR} and ACME webroot..."
install -d -m 0755 -o "${DEPLOY_USER}" -g "${DEPLOY_USER}" "${APP_DIR}"
if [ ! -d "${APP_DIR}/.git" ]; then
  su - "${DEPLOY_USER}" -c "git clone --branch '${REPO_BRANCH}' '${REPO_URL}' '${APP_DIR}'"
else
  echo "    Git repository already present at ${APP_DIR}."
fi
install -d -m 0750 -o "${DEPLOY_USER}" -g "${DEPLOY_USER}" "${APP_DIR}/certs"
install -d -m 0750 -o "${DEPLOY_USER}" -g "${DEPLOY_USER}" "${APP_DIR}/backups/postgres"
install -d -m 0755 -o root -g root /var/www/certbot

echo ""
echo "Bootstrap complete!"
echo "Next steps:"
echo "  1. Log in as ${DEPLOY_USER}:  ssh -i DjangoAir.pem ${DEPLOY_USER}@<YOUR_ELASTIC_IP>"
echo "  2. Create ${APP_DIR}/.env.prod from .env.prod.example"
echo "  3. Issue TLS cert:            sudo ${APP_DIR}/scripts/init_tls_certbot.sh <your-domain> <your-email>"
echo "  4. Install 03:00 UTC backups: sudo ${APP_DIR}/scripts/install_backup_schedule.sh"
echo "  5. Launch stack:              cd ${APP_DIR} && ./scripts/deploy_prod.sh"
