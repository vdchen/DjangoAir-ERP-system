# Deploying DjangoAir ERP on AWS EC2 (`t3.small`) + Free DuckDNS + Let's Encrypt

This runbook deploys **DjangoAir ERP (`v1.2.0`)** on an **AWS EC2 `t3.small`** (Ubuntu 24.04 LTS `x86_64`, 2 vCPU, 2 GiB RAM + 2 GB Linux swap, 30 GiB `gp3` SSD) with:
- Free **DuckDNS** subdomain (`<yourname>.duckdns.org`) + **Let's Encrypt TLS 1.3** (`nginx/nginx.prod.conf`)
- **Stripe Test Mode** payments & signed webhooks
- **Google OAuth2** social login
- **Real SMTP** transactional emails (PDF boarding passes with QR codes)
- **Live AI Copilot** (Google Gemini Free Tier or OpenAI)
- **24/7 Daily SHA-256 PostgreSQL Backups** (`postgres_backup` sidecar)
- **On-Demand Prometheus & Grafana** bound strictly to `127.0.0.1` (SSH tunnel only)
- **Automated GitHub Actions SSH Deployments** on `main` and `v*.*.*` tags

---

## 1. AWS Account & Instance Checklist

1. **Set a Billing Budget Alert (recommended + earns AWS Free Tier onboarding credits)**:
   - Open **AWS Billing and Cost Management → Budgets → Create a budget → Zero spend / Monthly cost budget** (e.g. `$5` alert email).
2. **Launch EC2 Instance**:
   - **AMI**: Ubuntu Server 24.04 LTS (HVM), SSD Volume Type (`x86_64`)
   - **Instance type**: `t3.small` (2 vCPU, 2 GiB RAM — eligible under the AWS Free Plan)
   - **Key pair**: Create/download `.pem` key (e.g. `DjangoAir.pem`), then restrict permissions locally:
     ```bash
     chmod 400 ~/Downloads/DjangoAir.pem
     ```
   - **Security Group inbound rules**: Allow ONLY `SSH (22)`, `HTTP (80)`, and `HTTPS (443)`.
   - **Storage**: `30 GiB gp3` root volume.
3. **Attach an Elastic IP (Static IPv4)**:
   - Go to **EC2 → Network & Security → Elastic IPs → Allocate Elastic IP address**.
   - Select the new Elastic IP → **Actions → Associate Elastic IP address** → choose your EC2 instance, leave **Private IP address blank**, and click **Associate**.

---

## 2. Configure Free DuckDNS Subdomain

1. Sign in at [duckdns.org](https://www.duckdns.org/) with GitHub or Google.
2. Add a subdomain (e.g. `djangoair-erp` → `djangoair-erp.duckdns.org`).
3. Replace `current ip` with your **AWS Elastic IP** and click **update ip**.
4. Verify DNS propagation from your laptop:
   ```bash
   dig +short djangoair-erp.duckdns.org
   ```

---

## 3. Bootstrap the Ubuntu 24.04 Server (One-Time)

SSH into your server as `ubuntu`:
```bash
ssh -i ~/Downloads/DjangoAir.pem ubuntu@<YOUR_ELASTIC_IP>
```

Run the bootstrap script (creates `deploy` user with your SSH key, 2 GB swapfile, UFW firewall, Docker Engine + Compose v2, Certbot, and `/opt/djangoair`):
```bash
curl -fsSL https://raw.githubusercontent.com/vdchen/DjangoAir-ERP-system/main/scripts/bootstrap_vps.sh -o /tmp/bootstrap_vps.sh
sudo bash /tmp/bootstrap_vps.sh
exit
```

Reconnect as the non-root `deploy` user:
```bash
ssh -i ~/Downloads/DjangoAir.pem deploy@<YOUR_ELASTIC_IP>
cd /opt/djangoair
```

---

## 4. Gather Your 4 Free/Sandbox Integration Credentials

1. **Stripe Test Mode** (`$0`):
   - Create/open a Stripe account, toggle **Test mode** ON.
   - Copy **Secret key** (`sk_test_...`) from **Developers → API keys**.
   - Under **Developers → Webhooks → Add endpoint**:
     - URL: `https://<YOUR_DOMAIN>/api/v1/payments/webhooks/stripe/`
     - Events: `payment_intent.succeeded`, `payment_intent.payment_failed`
     - Copy **Signing secret** (`whsec_...`).
2. **Google OAuth2** (`$0`):
   - Open [Google Cloud Console](https://console.cloud.google.com/) → **APIs & Services → OAuth consent screen** (External, Testing mode; add your Gmail under Test users).
   - **Credentials → Create Credentials → OAuth client ID → Web application**:
     - **Authorized JavaScript origins**: `https://<YOUR_DOMAIN>`
     - Copy **Client ID** (`...apps.googleusercontent.com`) and **Client Secret**.
3. **Real Transactional SMTP** (`$0`):
   - **Option A — Brevo (recommended, 300 free emails/day)**: Sign up at [brevo.com](https://www.brevo.com/) → **SMTP & API → SMTP** → copy `EMAIL_HOST=smtp-relay.brevo.com`, `EMAIL_PORT=587`, login email, and generated SMTP key. Verify your sender email in **Senders, Domains & IPs**.
   - **Option B — Gmail App Password**: Enable 2FA on Google Account → create an App Password → use `EMAIL_HOST=smtp.gmail.com`, `EMAIL_PORT=587`, `EMAIL_HOST_USER=you@gmail.com`, `EMAIL_HOST_PASSWORD=<16-char app password>`.
4. **Live AI Copilot LLM** (`$0` free tier):
   - **Option A — Google Gemini (free tier)**: Create an API key in [Google AI Studio](https://aistudio.google.com/apikey) → set `AI_COPILOT_PROVIDER=gemini` and `GEMINI_API_KEY=...`.
   - **Option B — OpenAI**: Create a key in [OpenAI Platform](https://platform.openai.com/) → set `AI_COPILOT_PROVIDER=openai` and `OPENAI_API_KEY=...`.

---

## 5. Create `/opt/djangoair/.env.prod`

Copy the production template and generate strong cryptographic secrets:
```bash
cp .env.prod.example .env.prod
chmod 600 .env.prod

# Helper: generate strong random secrets to paste into .env.prod
python3 -c 'import secrets; print("DJANGO_SECRET_KEY=" + secrets.token_urlsafe(50))'
python3 -c 'import secrets; print("POSTGRES_PASSWORD=" + secrets.token_urlsafe(24))'
python3 -c 'import secrets; print("WEBHOOK_DEFAULT_SECRET=" + secrets.token_urlsafe(32))'
python3 -c 'import secrets; print("GRAFANA_ADMIN_PASSWORD=" + secrets.token_urlsafe(18))'
```

Edit `.env.prod` (`nano .env.prod`) and update:
- `DOMAIN_NAME=<YOUR_DOMAIN>` (e.g. `djangoair-erp.duckdns.org`)
- `DJANGO_ALLOWED_HOSTS=<YOUR_DOMAIN>,localhost,127.0.0.1,backend`
- `CORS_ALLOWED_ORIGINS=https://<YOUR_DOMAIN>`
- `CSRF_TRUSTED_ORIGINS=https://<YOUR_DOMAIN>`
- `DJANGO_SECRET_KEY`, `POSTGRES_PASSWORD`, `WEBHOOK_DEFAULT_SECRET`, `GRAFANA_ADMIN_PASSWORD`
- `EMAIL_HOST`, `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`, `DEFAULT_FROM_EMAIL`
- `GOOGLE_OAUTH_CLIENT_ID`, `GOOGLE_OAUTH_CLIENT_SECRET`
- `PAYMENT_PROVIDER=stripe`, `STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET`
- `AI_COPILOT_PROVIDER=gemini` (or `openai`) + `GEMINI_API_KEY` (or `OPENAI_API_KEY`)

---

## 6. Issue Let's Encrypt TLS Certificate & Launch

1. Issue your free Let's Encrypt TLS certificate and install automatic renewal hooks:
   ```bash
   sudo /opt/djangoair/scripts/init_tls_certbot.sh <YOUR_DOMAIN> <YOUR_EMAIL>
   ```
2. Launch the full production stack (GHCR pull + PostgreSQL/Redis/Django/Celery/Nginx + daily backup sidecar):
   ```bash
   cd /opt/djangoair
   ./scripts/deploy_prod.sh
   ```
3. *(Optional one-time)* Seed demo flights, aircraft, crew, loyalty tiers, and accounts (production images automatically run migrations on boot and skip demo seeding by default):
   ```bash
   docker compose --env-file .env.prod -f docker-compose.yml -f docker-compose.prod.yml \
     exec backend python manage.py seed_demo_data
   ```
   Or create your own admin superuser:
   ```bash
   docker compose --env-file .env.prod -f docker-compose.yml -f docker-compose.prod.yml \
     exec backend python manage.py createsuperuser
   ```

---

## 7. Enable Automated GitHub Actions Deployments

In GitHub → **Repository Settings → Environments → `production`** (or **Settings → Secrets and variables → Actions**):

- **Secrets**:
  - `DEPLOY_HOST`: `<YOUR_ELASTIC_IP>`
  - `DEPLOY_USER`: `deploy`
  - `DEPLOY_SSH_KEY`: full contents of your private `DjangoAir.pem` file (including `-----BEGIN ...-----` and `-----END ...-----`)
- **Variables**:
  - `PROD_APP_URL`: `https://<YOUR_DOMAIN>`

Every push to `main` or tag `v*.*.*` now builds and pushes hardened GHCR images and automatically rolls them out to your EC2 server via `scripts/deploy_prod.sh`.

---

## 8. Daily Backups & SSH-Tunneled Grafana Observability

### Verify Daily PostgreSQL Backups
Backups run automatically every 24h in the `postgres_backup` sidecar with SHA-256 checksums:
```bash
ls -lh /opt/djangoair/backups/postgres/
```

### Open Grafana & Prometheus Safely (On-Demand on `t3.small`)
To keep memory usage under ~1 GB during normal operation on `t3.small`, Prometheus and Grafana are disabled by default and bound strictly to `127.0.0.1` when enabled.

1. Start observability on the server:
   ```bash
   cd /opt/djangoair
   ENABLE_OBSERVABILITY=true ./scripts/deploy_prod.sh
   ```
2. From your local machine, open an SSH tunnel:
   ```bash
   ssh -i ~/Downloads/DjangoAir.pem -L 3000:127.0.0.1:3000 -L 9090:127.0.0.1:9090 deploy@<YOUR_ELASTIC_IP>
   ```
3. Visit `http://localhost:3000` (Grafana — user `admin`, password from `GRAFANA_ADMIN_PASSWORD`) and `http://localhost:9090` (Prometheus).
4. Stop observability when done to reclaim ~260 MB RAM:
   ```bash
   cd /opt/djangoair
   docker compose --env-file .env.prod -f docker-compose.yml -f docker-compose.prod.yml --profile observability stop prometheus grafana
   ```
