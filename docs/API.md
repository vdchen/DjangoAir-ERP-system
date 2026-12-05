# DjangoAir ERP — API & Integration Contracts (`v1.3.1`)

All REST API endpoints are served under `/api/v1/` through Nginx. DRF defaults to fail-closed `IsAuthenticated` (`AllowAny` only on explicitly public endpoints). Authenticated requests pass `Authorization: Bearer <access_token>`.

## 1. Health, Docs, Auth & Accounts

| Method | Path | Access | Description |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/v1/health/` · `/live/` · `/ready/` | Public | Liveness & readiness probes (pings PostgreSQL 16 + Redis 7) |
| `GET` | `/api/v1/docs/` · `/api/v1/schema/` | Admin (`IsAdminUser`) in prod; Public in dev | Self-hosted WhiteNoise Swagger UI (`SpectacularSwaggerSplitView`, strict-CSP safe) |
| `POST` | `/api/v1/auth/login/` | Public (Throttled) | Issue short-lived `access` (15m) + rotating `refresh` (7d) JWTs with `role` & `is_superuser` claims |
| `POST` | `/api/v1/auth/refresh/` | Public (Throttled) | Rotate & blacklist refresh token |
| `POST` | `/api/v1/auth/logout/` | Authenticated | Blacklist submitted refresh token server-side |
| `POST` | `/api/v1/auth/register/` | Public (Throttled) | Register customer account (enforces Django strong password validators) |
| `POST` | `/api/v1/auth/password/change/` | Authenticated | Change password & revoke existing refresh tokens |
| `POST` | `/api/v1/auth/password/reset/` · `.../confirm/` | Public (Throttled) | Request & confirm signed one-time password reset / guest password setup (`uid`, `token`, `new_password`) |
| `GET` | `/api/v1/auth/google/config/` | Public | Expose Google OAuth client config (dev mock disabled in prod) |
| `POST` | `/api/v1/auth/google/` | Public (Throttled) | Local JWKS Google ID-token login (returns `409` instead of silent auto-link onto existing password accounts) |
| `POST` | `/api/v1/auth/google/link/` | Authenticated | Explicitly link verified Google account to currently authenticated customer |
| `GET` | `/api/v1/auth/me/` | Authenticated | Current user profile, role, linked providers, and customer balance |
| `GET/POST/DELETE` | `/api/v1/staff/users/` · `.../<id>/` | Supervisor | Manage Gate Managers and Check-in Managers |

## 2. Fleet, Flights & Seat Holds

| Method | Path | Access | Description |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/v1/fleet/{airports,airplanes,seat-types}/` | Public | List airports, aircraft cabin configs, and seat multipliers |
| `GET` | `/api/v1/flights/search/` | Public | SQL-filtered one-way & round-trip search (`origin`, `destination`, `date`, `return_date`, `passengers`) |
| `GET` | `/api/v1/flights/<id>/` | Public | Flight details, live seat availability, and options |
| `GET` | `/api/v1/flights/<id>/seat-map/` | Public | Interactive cabin seat map (`ECO` 6-col; `BUS`/`FST` 4-col) with Redis Lua holds |
| `POST/DELETE` | `/api/v1/flights/<id>/seat-holds/` | Public (Throttled) | Place/release atomic Redis Lua TTL holds (max 4 seats/req, 600s max TTL, owner token verified) |
| `GET/POST` | `/api/v1/staff/flights/` | Check-in+ / Supervisor | List flights; Supervisor creates flights (blocks `GROUNDED` aircraft) |
| `POST` | `/api/v1/staff/flights/<id>/cancel/` | Supervisor | Cancel flight with `resolution_mode="REFUND"` (default: immediate prorated Stripe async refund or local balance credit; permanently blocks `$0` Copilot rebooking) or `"PASSENGER_CHOICE"` (marks paid tickets `DISRUPTED` so passengers choose either `$0` Copilot rebooking OR 100% leg refund). Marks round-trips with remaining active leg `PARTIALLY_CANCELLED`. |
| `GET/POST/PATCH/DELETE` | `/api/v1/staff/options/` · `.../<id>/` | Check-in+ / Supervisor | Manage flight extra options |

## 3. Bookings, Payments & Customer Personal Cabinet

| Method | Path | Access | Description |
| :--- | :--- | :--- | :--- |
| `POST` | `/api/v1/bookings/validate-discount/` | Public (Throttled) | Preview promo discount (tier-gated promos require authenticated qualifying customer) |
| `POST` | `/api/v1/bookings/` | Public / Auth (`Idempotency-Key`) | Atomic `of=("self",)` seat-locked booking (`RESERVED`); returns signed `access_token` |
| `GET` | `/api/v1/bookings/<reference>/` | Owner, Staff, or `?access_token=<signed>` | Retrieve booking & ticket details (unsigned anonymous requests return `401`/`403`) |
| `GET` | `/api/v1/payments/config/` | Public | Active `payment_provider` (`stripe`/`emulated`) & `stripe_publishable_key` |
| `POST` | `/api/v1/payments/create-intent/` | Public / Auth (`Idempotency-Key`) | Create Stripe `PaymentIntent` outside DB locks for booking checkout or balance top-up |
| `POST` | `/api/v1/payments/charge/` | Public / Auth (`Idempotency-Key`) | Lock-free 3-phase Stripe/Emulated charge or authenticated Cabinet Balance debit (raw PAN/CVV rejected in Stripe mode; `Retry-After: 1` on in-flight `409`) |
| `POST` | `/api/v1/payments/webhooks/stripe/` | Stripe Signed (`Stripe-Signature`) | Verified `payment_intent.succeeded` / `charge.refunded` / `refund.updated` reconciliation with terminal-state guards, late-cancel Stripe refund initiation, and DB-crash recovery via `metadata.payment_id` |
| `GET` | `/api/v1/payments/<id>/invoice/` · `.../invoice.pdf` | Owner, Staff, or `?access_token=<signed>` | Itemized JSON invoice or printable PDF invoice |
| `GET` | `/api/v1/cabinet/overview/` | Authenticated | Personal cabinet: profile, balance, upcoming & previous tickets |
| `POST` | `/api/v1/cabinet/balance/top-up/` | Authenticated (`Idempotency-Key`) | Ledgered card/Stripe balance top-up (`$1.00`–`$10,000.00`) |
| `POST` | `/api/v1/cabinet/tickets/<ticket_code>/check-in/` | Authenticated (Owner) | Online check-in (`PAID` -> `CHECKED_IN`; blocks cancelled bookings, `DISRUPTED`, refunded, or rebooked tickets) |
| `POST` | `/api/v1/cabinet/tickets/<ticket_code>/claim-refund/` | Authenticated (Owner) | Claim 100% leg refund for a `DISRUPTED` ticket (mutually exclusive with Copilot rebooking; voids pending proposals and routes refund via Stripe async `PaymentRefund` or local balance) |
| `GET` | `/api/v1/cabinet/tickets/<ticket_code>/boarding-pass.pdf` | Authenticated (Owner) | Redis-cached PDF boarding pass with QR code (`PAID`/`CHECKED_IN`/`BOARDED` only; supports remaining active leg on `PARTIALLY_CANCELLED` round-trips) |

## 4. AI Copilot, Loyalty & GDPR Privacy

| Method | Path | Access | Description |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/v1/copilot/config/` | Authenticated | Honest runtime config: `provider`, `mode` (`live_llm` vs `deterministic_fallback`), `retrieval_engine` (`bm25_stemmed_trigram`), and `security_boundaries` |
| `POST` | `/api/v1/copilot/assist/` | Authenticated + `AI_COPILOT_PROCESSING` Consent | BM25+stemming Policy RAG + grounded disruption assistant creating deduplicated, paid-only, time-bounded HITL `RebookingProposal` (auto-supersedes older pending proposals) |
| `POST` | `/api/v1/copilot/proposals/<id>/{confirm,reject}/` | Owner or Supervisor | Execute atomic single-use rebooking (`$0` involuntary for `DISRUPTED` tickets only, permanently marking `DisruptionResolution.REBOOKED` to prevent double-dip) or reject proposal |
| `GET` | `/api/v1/loyalty/me/` | Authenticated | SkyMiles balance, lifetime miles, tier (`BRONZE`–`PLATINUM`), and miles transaction history |
| `GET/POST` | `/api/v1/privacy/consents/` | Authenticated | View & toggle immutable GDPR consent records |
| `POST` | `/api/v1/privacy/export/` | Authenticated | GDPR Art. 15/20 DSAR personal data JSON export (bookings, payments, loyalty, proposals, emails, consents) |
| `POST` | `/api/v1/privacy/erase/` | Authenticated (Customer) | GDPR Art. 17 accounting-safe full PII anonymization & JWT revocation (staff accounts blocked) |

## 5. Staff Operations, Crew, Maintenance, Analytics & Integrations

| Method | Path | Access | Description |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/v1/staff/tickets/` · `.../<ticket_code>/` | Gate Manager+ | Search & inspect passenger tickets |
| `POST` | `/api/v1/staff/gate/board/` | Gate Manager+ | Board checked-in passenger by `ticket_code` (blocked if aircraft `GROUNDED`) |
| `POST` | `/api/v1/staff/checkin/` | Check-in Manager+ | Counter check-in, attach extra options, collect luggage fee |
| `GET/POST` | `/api/v1/staff/crew/` · `/staff/crew/assignments/` | Check-in+ / Supervisor | Manage pilots/cabin crew & enforce type-rating + 10h rest compliance |
| `GET/POST` | `/api/v1/staff/maintenance/` · `.../<id>/complete/` | Check-in+ / Supervisor | Log aircraft maintenance, auto-ground on AOG critical, and clear airworthiness |
| `GET` | `/api/v1/staff/analytics/` | Supervisor | Revenue, load factor, luggage fees, cancellation rate & route breakdown |
| `GET/POST` | `/api/v1/integrations/webhooks/` · `.../deliveries/` | Supervisor | Manage SSRF-validated partner webhooks & view redacted delivery logs |
| `GET/POST` | `/api/v1/integrations/outbox/` · `.../<id>/replay/` | Supervisor | Inspect Transactional Outbox / DLQ and enqueue async replay |

## 6. Hardened Companion Services (`mobile_ws` & `webhook_mock`)

- **Mobile WebSocket (`wss://<host>/socket.io/`, `/mobile-mock/`)**:
  - In production, Socket.IO connections require a valid JWT (`auth: { token }` or `Authorization: Bearer ...`). Only `SUPERVISOR`/`is_superuser` tokens may join `all_events` or read `GET /mobile-mock/events`. Payloads redact passenger emails/passports.
- **Webhook Receiver (`POST/GET/DELETE /mock-webhook/events`, `/mock-webhook/`)**:
  - Verifies `X-DjangoAir-Signature-V2` (`hmac_sha256(secret, "<timestamp>.<raw_body>")`) and `X-DjangoAir-Timestamp` (`<=300s` drift). In production, `GET` and `DELETE /mock-webhook/events` require a Supervisor Bearer JWT.
