# Deploying DjangoAir ERP (`v1.3.0`) on AWS EC2 (`t3.small`) + Free DuckDNS + Let's Encrypt

This runbook deploys **DjangoAir ERP (`v1.3.0`)** on an **AWS EC2 `t3.small`** (Ubuntu 24.04 LTS `x86_64`, 2 vCPU, 2 GiB RAM + 2 GB Linux swap, 30 GiB `gp3` SSD) within a steady-state container memory budget of **`1,856 MB <= 1,920 MB`**, featuring:
- Free **DuckDNS** subdomain (`djangoair-erp.duckdns.org`) + **zero-downtime Let's Encrypt TLS 1.3** (`nginx/nginx.prod.conf` + `--webroot` renewal)
- **PCI-DSS SAQ-A Stripe Elements** checkout & verified webhooks (`PAYMENT_PROVIDER=stripe` enforced in `prod.py`)
- **Split password-protected Redis 7** (`redis` AOF `noeviction` broker + `redis_cache` `allkeys-lru` cache/holds)
- **Self-hosted, admin-gated Swagger UI** at `/api/v1/docs/` via `WhiteNoise` + `/static/` (zero `'unsafe-inline'` scripts under CSP)
- **Hardened in-place `mobile_ws` & `webhook_mock`** monitors (PyJWT supervisor auth, PII redaction, XSS-free JS)
- **Google OAuth2** (local JWKS verification + explicit linking), **Real SMTP** emails, and **Live AI Copilot** (Gemini/OpenAI)
- **Zero-Idle Daily `03:00 UTC` Scheduled PostgreSQL Backups** (host systemd timer / cron + relative SHA-256 checksums + optional **AWS S3 SSE** offsite sync)
- **CI-Gated Automated GitHub Actions SSH Deployments** with immutable `sha-<7>`/semver tags, pinned `DEPLOY_SSH_KNOWN_HOSTS`, and automatic rollback via `.last_good_image_tag`

---

## 1. AWS Account & Instance Checklist

1. **Set a Billing Budget Alert**: **AWS Billing → Budgets → Create a budget** (e.g. `$5` alert email).
2. **Launch EC2 Instance**:
   - **AMI**: Ubuntu Server 24.04 LTS (`x86_64`) · **Instance type**: `t3.small` (2 vCPU, 2 GiB RAM) · **Storage**: `30 GiB gp3`
   - **Security Group inbound rules**: Allow ONLY `SSH (22)`, `HTTP (80)`, and `HTTPS (443)`.
   - Restrict `.pem` key locally: `chmod 400 ~/Downloads/DjangoAir.pem`.
3. **Attach an Elastic IP (Static IPv4)** and point your **DuckDNS** subdomain (`djangoair-erp.duckdns.org`) to it (`dig +short djangoair-erp.duckdns.org`).

---

## 2. Bootstrap Ubuntu 24.04 Server (One-Time)

```bash
ssh -i ~/Downloads/DjangoAir.pem ubuntu@<YOUR_ELASTIC_IP>
curl -fsSL https://raw.githubusercontent.com/vdchen/DjangoAir-ERP-system/main/scripts/bootstrap_vps.sh -o /tmp/bootstrap_vps.sh
sudo bash /tmp/bootstrap_vps.sh
exit
```

Reconnect as `deploy`:
```bash
ssh -i ~/Downloads/DjangoAir.pem deploy@<YOUR_ELASTIC_IP>
cd /opt/djangoair
```

---

## 3. Configure `/opt/djangoair/.env.prod` (`v1.3.0` Required Variables)

`config/settings/prod.py` and `scripts/deploy_prod.sh` **fail fast** if any required secret or production setting is missing or left at a dev default.

```bash
cp .env.prod.example .env.prod
chmod 600 .env.prod

# Generate strong cryptographic secrets to paste into .env.prod
python3 -c 'import secrets; print("DJANGO_SECRET_KEY=" + secrets.token_urlsafe(50))'
python3 -c 'import secrets; print("POSTGRES_PASSWORD=" + secrets.token_urlsafe(24))'
python3 -c 'import secrets; print("REDIS_PASSWORD=" + secrets.token_urlsafe(24))'
python3 -c 'import secrets; print("FLASK_SECRET_KEY=" + secrets.token_urlsafe(32))'
python3 -c 'import secrets; print("WEBHOOK_DEFAULT_SECRET=" + secrets.token_urlsafe(32))'
python3 -c 'import secrets; print("GRAFANA_ADMIN_PASSWORD=" + secrets.token_urlsafe(18))'
```

Set these required values in `/opt/djangoair/.env.prod`:
- **Domain & Origins**: `DOMAIN_NAME=djangoair-erp.duckdns.org`, `DJANGO_ALLOWED_HOSTS=djangoair-erp.duckdns.org,localhost,127.0.0.1,backend`, `CORS_ALLOWED_ORIGINS=https://djangoair-erp.duckdns.org`, `CSRF_TRUSTED_ORIGINS=https://djangoair-erp.duckdns.org`, `FRONTEND_BASE_URL=https://djangoair-erp.duckdns.org`
- **Core Secrets**: `DJANGO_SECRET_KEY`, `POSTGRES_PASSWORD`, `REDIS_PASSWORD`, `FLASK_SECRET_KEY`, `WEBHOOK_DEFAULT_SECRET`, `GRAFANA_ADMIN_PASSWORD`
- **Split Authenticated Redis URLs**:
  - `REDIS_URL=redis://:${REDIS_PASSWORD}@redis:6379/0`
  - `CELERY_BROKER_URL=redis://:${REDIS_PASSWORD}@redis:6379/0`
  - `CELERY_RESULT_BACKEND=redis://:${REDIS_PASSWORD}@redis:6379/1`
  - `REDIS_CACHE_URL=redis://:${REDIS_PASSWORD}@redis_cache:6379/0`
- **Stripe Elements (Required in `prod`)**:
  - `PAYMENT_PROVIDER=stripe`
  - `STRIPE_PUBLISHABLE_KEY=pk_test_...` (or `pk_live_...`)
  - `STRIPE_SECRET_KEY=sk_test_...` (or `sk_live_...`)
  - `STRIPE_WEBHOOK_SECRET=whsec_...` (endpoint: `https://djangoair-erp.duckdns.org/api/v1/payments/webhooks/stripe/`, events: `payment_intent.succeeded`, `payment_intent.payment_failed`)
- **Admin-Gated Self-Hosted Swagger UI**: `ENABLE_API_DOCS=1`, `API_DOCS_REQUIRE_ADMIN=1`
- **Transactional SMTP**: `EMAIL_HOST`, `EMAIL_PORT=587`, `EMAIL_USE_TLS=1`, `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`, `DEFAULT_FROM_EMAIL`
- **Google OAuth2 (One-Click GIS)**: `GOOGLE_OAUTH_CLIENT_ID` (add `https://djangoair-erp.duckdns.org` to **Authorized JavaScript origins** in Google Cloud Console → OAuth 2.0 Client ID)
- **Rolling Flight Schedule (Celery Beat)**: `ROLLING_FLIGHT_SCHEDULE_ENABLED=1`, `ROLLING_FLIGHT_HORIZON_DAYS=14` (automatically marks past flights `DEPARTED` and keeps daily departures populated 14 days ahead; run `python manage.py maintain_flight_schedule` anytime for an immediate top-up)
- **AI Copilot**: `AI_COPILOT_PROVIDER=gemini` (or `openai`) + `GEMINI_API_KEY` (or `OPENAI_API_KEY`)
- **Optional Offsite S3 Backups**: `BACKUP_S3_URI=s3://<your-bucket>/djangoair-backups` (uses instance IAM role or `AWS_*` env vars with AES-256 SSE)
- **Optional Internal Webhook Mock Whitelist**: `WEBHOOK_ALLOWED_INTERNAL_URLS=http://webhook_mock:5002/mock-webhook/events` (only if you want prod SSRF guard to allow delivering to the internal showcase webhook monitor)

---

## 4. Zero-Downtime TLS, Scheduled Daily Backups & Rollout

1. **Issue / Migrate to Zero-Downtime Let's Encrypt Webroot Renewal**:
   ```bash
   sudo /opt/djangoair/scripts/init_tls_certbot.sh djangoair-erp.duckdns.org <YOUR_EMAIL>
   ```
   Certificates renew automatically via `--webroot` (`/var/www/certbot`) followed by `nginx -s reload` with **zero Nginx downtime**.

2. **Install the Daily `03:00 UTC` Scheduled Backup Timer (0 MB idle RAM)**:
   ```bash
   sudo /opt/djangoair/scripts/install_backup_schedule.sh
   ```
   Verify timer status: `systemctl list-timers djangoair-backup.timer`. Run an immediate on-demand backup check anytime with `/opt/djangoair/scripts/run_daily_backup.sh`.

3. **Deploy the Production Stack** (pre-flight secret validation, single-shot migration container, automatic rollback on health failure):
   ```bash
   cd /opt/djangoair
   ./scripts/deploy_prod.sh
   ```

4. **Create Admin Superuser** (required to view `/admin/` and prod `/api/v1/docs/`):
   ```bash
   docker compose --env-file .env.prod -f docker-compose.yml -f docker-compose.prod.yml \
     exec backend python manage.py createsuperuser
   ```

---

## 5. CI-Gated GitHub Actions Automated Deployments

In GitHub → **Repository Settings → Environments → `production`**:

- **Secrets**:
  - `DEPLOY_HOST`: `<YOUR_ELASTIC_IP>`
  - `DEPLOY_USER`: `deploy`
  - `DEPLOY_SSH_KEY`: Private `.pem` key contents
  - `DEPLOY_SSH_KNOWN_HOSTS`: Pinned host key generated via `ssh-keyscan -H <YOUR_ELASTIC_IP>` (required — `StrictHostKeyChecking=yes` is enforced)
- **Variables**:
  - `PROD_APP_URL`: `https://djangoair-erp.duckdns.org`

---

## 6. Backup Verification, Restore & SSH-Tunneled Observability

### Verify & Test Restore of Daily Backups
```bash
ls -lh /opt/djangoair/backups/postgres/
(cd /opt/djangoair/backups/postgres && sha256sum -c *.dump.sha256)
```

### Open Grafana & Prometheus Safely (On-Demand on `t3.small`)
```bash
# Start observability bound strictly to 127.0.0.1
cd /opt/djangoair && ENABLE_OBSERVABILITY=true ./scripts/deploy_prod.sh

# From your laptop, open SSH tunnel
ssh -i ~/Downloads/DjangoAir.pem -L 3000:127.0.0.1:3000 -L 9090:127.0.0.1:9090 deploy@<YOUR_ELASTIC_IP>

# Stop observability when done to reclaim ~260 MB RAM
docker compose --env-file .env.prod -f docker-compose.yml -f docker-compose.prod.yml \
  --profile observability stop prometheus grafana
```
