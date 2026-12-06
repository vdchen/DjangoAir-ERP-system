<template>
  <section>
    <div v-if="error" class="alert alert-danger d-flex justify-content-between align-items-center">
      <span>{{ error }}</span>
      <button class="btn-close" @click="error = ''"></button>
    </div>
    <div v-if="success" class="alert alert-success d-flex justify-content-between align-items-center">
      <span>{{ success }}</span>
      <button class="btn-close" @click="success = ''"></button>
    </div>

    <!-- Unauthenticated Sign-In, Password Reset & Google OAuth2 -->
    <CabinetAuthCard
      v-if="!overview"
      :login-form="loginForm"
      :google-config="googleConfig"
      :google-mock="googleMock"
      :loading="loading"
      :show-demo-fill="demoCredsEnabled"
      :reset-params="resetParams"
      @login="login"
      @google-mock="loginWithGoogleMock"
      @google-credential="loginWithGoogleCredential"
      @fill-demo="fillDemoCustomer"
      @request-reset="requestPasswordReset"
      @confirm-reset="confirmPasswordReset"
    />

    <!-- Authenticated Personal Cabinet -->
    <div v-else>
      <div class="row g-4 mb-4">
        <div class="col-lg-8">
          <div class="da-card p-4 h-100 d-flex justify-content-between align-items-center flex-wrap gap-3">
            <div>
              <div class="small text-uppercase fw-bold text-muted" style="letter-spacing: 0.06em;">
                Personal Cabinet
              </div>
              <h1 class="h4 fw-bold mb-1">
                Welcome back, {{ overview.user.first_name || overview.user.email }}
                <span
                  v-if="overview.user.social_providers && overview.user.social_providers.includes('GOOGLE')"
                  class="badge text-bg-light border text-dark ms-2 align-middle"
                  style="font-size: 0.72rem;"
                >
                  Google Connected
                </span>
              </h1>
              <div class="text-muted small">{{ overview.user.email }}</div>
            </div>
            <div class="d-flex gap-2 flex-wrap">
              <button
                id="cabinet-security-toggle-btn"
                class="btn btn-outline-primary btn-sm"
                type="button"
                @click="showSecurityPanel = !showSecurityPanel"
              >
                Account Security
              </button>
              <button id="cabinet-signout-btn" class="btn btn-outline-secondary btn-sm" @click="logout">
                Sign Out
              </button>
            </div>
          </div>
        </div>
        <div class="col-lg-4">
          <div class="da-card p-4 h-100">
            <div class="small text-uppercase fw-bold text-muted" style="letter-spacing: 0.06em;">Account Balance</div>
            <div class="fs-3 fw-bold text-primary mb-2">${{ overview.balance }}</div>
            <div v-if="paymentConfig.provider === 'stripe'" class="mb-2">
              <div id="stripe-topup-element" class="form-control form-control-sm py-2 mb-2"></div>
              <StripeTestCardsHint
                :provider="paymentConfig.provider"
                :publishable-key="paymentConfig.stripe_publishable_key"
                compact
              />
            </div>
            <div class="input-group input-group-sm">
              <input v-model.number="topUpAmount" type="number" min="10" max="10000" class="form-control" />
              <button
                id="cabinet-topup-btn"
                class="btn btn-outline-primary fw-semibold"
                :disabled="loading"
                @click="topUpBalance"
              >
                {{ paymentConfig.provider === "stripe" ? "+ Top Up (Stripe)" : "+ Top Up (Sandbox)" }}
              </button>
            </div>
          </div>
        </div>
      </div>

      <!-- Password Change & Explicit Google Linking Panel -->
      <div v-if="showSecurityPanel" class="da-card p-4 mb-4">
        <div class="row g-4">
          <div class="col-md-6">
            <h2 class="h6 fw-bold mb-2">Change Password</h2>
            <form @submit.prevent="changePassword">
              <div class="mb-2">
                <input
                  id="change-old-password"
                  v-model="passwordForm.old_password"
                  type="password"
                  class="form-control form-control-sm"
                  placeholder="Current password"
                  required
                />
              </div>
              <div class="mb-2">
                <input
                  id="change-new-password"
                  v-model="passwordForm.new_password"
                  type="password"
                  minlength="8"
                  class="form-control form-control-sm"
                  placeholder="New strong password (min 8 chars)"
                  required
                />
              </div>
              <button id="change-password-btn" type="submit" class="btn btn-primary btn-sm" :disabled="loading">
                Update Password
              </button>
            </form>
          </div>
          <div v-if="googleConfig.enabled" class="col-md-6">
            <h2 class="h6 fw-bold mb-2">Link Google Account</h2>
            <p class="small text-muted mb-2">
              Explicitly link Google OAuth2 to your authenticated account (prevents silent pre-hijacking).
            </p>
            <div
              v-if="overview.user.social_providers && overview.user.social_providers.includes('GOOGLE')"
              class="small text-success fw-semibold"
            >
              Your Google account is linked.
            </div>
            <div v-else-if="googleConfig.dev_mock_enabled">
              <button
                id="google-mock-link-btn"
                type="button"
                class="btn btn-dark btn-sm"
                :disabled="loading"
                @click="linkGoogleMockAccount"
              >
                Link Google Account (Dev Mock)
              </button>
            </div>
            <div v-else-if="googleConfig.client_id">
              <div id="google-gsi-link-btn" ref="googleLinkBtn"></div>
              <div v-if="googleLinkError" class="small text-muted mt-2">{{ googleLinkError }}</div>
            </div>
          </div>
        </div>
      </div>

      <!-- Loyalty Miles & Frequent-Flyer Tier Card -->
      <LoyaltyCard :api="api" />

      <!-- Upcoming Flights -->
      <div class="da-card p-4 mb-4">
        <h2 class="h5 fw-bold mb-3">Upcoming Flights &amp; Online Check-In</h2>
        <div v-if="!overview.upcoming_tickets.length" class="text-muted small">
          No upcoming flights found.
        </div>
        <div v-else class="row g-3">
          <div v-for="t in overview.upcoming_tickets" :key="t.id" class="col-md-6">
            <div class="da-boarding-pass p-3 h-100 d-flex flex-column justify-content-between">
              <div>
                <div class="d-flex justify-content-between align-items-center mb-2">
                  <span class="da-ticket-code">{{ t.ticket_code }}</span>
                  <span class="badge" :class="statusBadge(t.status)">{{ t.status }}</span>
                </div>
                <div class="fw-bold fs-5 da-route-code">
                  {{ t.origin.code }} &rarr; {{ t.destination.code }}
                  <span class="fs-6 fw-normal text-muted ms-1">({{ t.flight_number }})</span>
                </div>
                <div class="small text-muted mb-2">
                  {{ formatDateTime(t.departure_time) }} &bull; Gate {{ t.gate }} &bull; Seat {{ t.seat_number }} ({{ t.seat_type.name }})
                </div>
                <div class="small">Passenger: <strong>{{ t.passenger.full_name }}</strong></div>
              </div>
              <div class="da-boarding-divider mt-3 pt-2 d-flex justify-content-between align-items-center flex-wrap gap-2">
                <small class="text-muted">Booking {{ t.booking_reference }}</small>
                <div class="d-flex gap-2 align-items-center">
                  <button
                    v-if="canDownloadBoardingPass(t.status)"
                    class="btn btn-outline-secondary btn-sm"
                    @click="downloadBoardingPass(t.ticket_code)"
                  >
                    PDF Boarding Pass (QR)
                  </button>
                  <button
                    v-if="t.status === 'PAID'"
                    class="btn da-btn-primary btn-sm"
                    @click="onlineCheckIn(t.ticket_code)"
                  >
                    Online Check-In
                  </button>
                  <span v-else-if="t.status === 'CHECKED_IN'" class="text-success small fw-semibold">
                    Boarding Pass Ready
                  </span>
                  <span v-else-if="t.status === 'RESERVED'" class="text-warning small fw-semibold">
                    Payment Required
                  </span>
                  <button
                    v-else-if="t.status === 'DISRUPTED'"
                    class="btn btn-outline-danger btn-sm"
                    :disabled="loading"
                    @click="claimDisruptionRefund(t.ticket_code)"
                  >
                    Claim 100% Refund
                  </button>
                </div>
              </div>
            </div>
          </div>
        </div>
      </div>

      <!-- AI Disruption & Rebooking Copilot -->
      <CopilotAssistant :api="api" @rebooked="loadOverview" />

      <!-- Previous Flights -->
      <div class="da-card p-4">
        <h2 class="h5 fw-bold mb-3">Previous Flights</h2>
        <div v-if="!overview.previous_tickets.length" class="text-muted small">
          No previous flights yet.
        </div>
        <div v-else class="table-responsive">
          <table class="table table-sm align-middle mb-0">
            <thead>
              <tr>
                <th>Ticket</th>
                <th>Flight</th>
                <th>Route</th>
                <th>Departure</th>
                <th>Seat</th>
                <th>Status</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="t in overview.previous_tickets" :key="t.id">
                <td><span class="da-ticket-code">{{ t.ticket_code }}</span></td>
                <td class="fw-semibold">{{ t.flight_number }}</td>
                <td class="da-route-code small">{{ t.origin.code }} &rarr; {{ t.destination.code }}</td>
                <td class="small">{{ formatDateTime(t.departure_time) }}</td>
                <td>{{ t.seat_number }}</td>
                <td><span class="badge" :class="statusBadge(t.status)">{{ t.status }}</span></td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>

      <!-- GDPR & Data Privacy Center -->
      <PrivacyCenter :api="api" :user-email="overview.user.email" @erased="logout" />
    </div>
  </section>
</template>

<script>
import { loadStripe } from "@stripe/stripe-js";
import { formatDateTime, generateIdempotencyKey } from "../../shared/api";
import { renderGoogleSignInButton } from "../../shared/googleIdentity";
import CabinetAuthCard from "./CabinetAuthCard.vue";
import CopilotAssistant from "./CopilotAssistant.vue";
import LoyaltyCard from "./LoyaltyCard.vue";
import PrivacyCenter from "./PrivacyCenter.vue";
import StripeTestCardsHint from "./StripeTestCardsHint.vue";

const DEMO_CREDS_ENABLED =
  typeof __ENABLE_DEMO_CREDS__ !== "undefined" && Boolean(__ENABLE_DEMO_CREDS__);
const DEMO_CUSTOMER_CREDS = DEMO_CREDS_ENABLED
  ? { email: "alice@example.com", password: ["Customer", "123!"].join("") }
  : null;

export default {
  name: "PersonalCabinet",
  components: { CabinetAuthCard, CopilotAssistant, LoyaltyCard, PrivacyCenter, StripeTestCardsHint },
  props: {
    api: { type: Object, required: true },
    prefillEmail: { type: String, default: "" },
    resetParams: { type: Object, default: null },
  },
  data() {
    return {
      demoCredsEnabled: DEMO_CREDS_ENABLED,
      loading: false,
      error: "",
      success: "",
      overview: null,
      showSecurityPanel: false,
      topUpAmount: 100,
      paymentConfig: {
        provider: "emulated",
        stripe_publishable_key: "",
      },
      stripeInstance: null,
      stripeTopUpElement: null,
      loginForm: {
        email: this.prefillEmail || "",
        password: "",
      },
      passwordForm: {
        old_password: "",
        new_password: "",
      },
      googleConfig: {
        enabled: false,
        client_id: "",
        dev_mock_enabled: false,
      },
      googleMock: {
        email: "google.traveler@gmail.com",
        first_name: "Elena",
        last_name: "Sky",
      },
      googleLinkError: "",
    };
  },
  watch: {
    showSecurityPanel(visible) {
      if (visible) {
        this.initGoogleLinkButton();
      }
    },
  },
  async mounted() {
    try {
      const [gCfg, pCfg] = await Promise.all([
        this.api.request("/auth/google/config/").catch(() => ({ enabled: false })),
        this.api.request("/payments/config/").catch(() => ({
          provider: "emulated",
          stripe_publishable_key: "",
        })),
      ]);
      this.googleConfig = gCfg;
      if (pCfg && pCfg.provider) {
        this.paymentConfig = pCfg;
      }
    } catch {
      this.googleConfig.enabled = false;
    }
    if (this.api.getToken()) {
      await this.loadOverview();
    }
  },
  beforeUnmount() {
    this.unmountTopUpStripe();
  },
  methods: {
    formatDateTime,
    canDownloadBoardingPass(ticketStatus) {
      return ["PAID", "CHECKED_IN", "BOARDED"].includes(ticketStatus);
    },
    statusBadge(status) {
      const map = {
        PAID: "text-bg-primary",
        CHECKED_IN: "text-bg-success",
        BOARDED: "text-bg-dark",
        CANCELLED: "text-bg-danger",
        RESERVED: "text-bg-warning",
        DISRUPTED: "text-bg-warning text-dark",
      };
      return map[status] || "text-bg-secondary";
    },
    unmountTopUpStripe() {
      if (this.stripeTopUpElement) {
        try {
          this.stripeTopUpElement.unmount();
        } catch {
          // Ignore already unmounted
        }
        this.stripeTopUpElement = null;
      }
    },
    async mountTopUpStripeIfNeeded() {
      if (this.paymentConfig.provider !== "stripe" || !this.paymentConfig.stripe_publishable_key) {
        return;
      }
      await this.$nextTick();
      const target = document.getElementById("stripe-topup-element");
      if (!target) return;
      this.unmountTopUpStripe();
      if (!this.stripeInstance) {
        this.stripeInstance = await loadStripe(this.paymentConfig.stripe_publishable_key);
      }
      if (!this.stripeInstance) return;
      const elements = this.stripeInstance.elements();
      this.stripeTopUpElement = elements.create("card");
      this.stripeTopUpElement.mount(target);
    },
    fillDemoCustomer() {
      if (!DEMO_CUSTOMER_CREDS) return;
      this.loginForm.email = DEMO_CUSTOMER_CREDS.email;
      this.loginForm.password = DEMO_CUSTOMER_CREDS.password;
    },
    async login() {
      this.error = "";
      this.loading = true;
      try {
        const res = await this.api.request("/auth/login/", {
          method: "POST",
          body: this.loginForm,
        });
        this.api.setTokens({ access: res.access, refresh: res.refresh });
        await this.loadOverview();
      } catch (err) {
        this.error = err.message;
      } finally {
        this.loading = false;
      }
    },
    async requestPasswordReset(email) {
      this.error = "";
      this.success = "";
      this.loading = true;
      try {
        const res = await this.api.request("/auth/password/reset/", {
          method: "POST",
          body: { email },
        });
        this.success = res.detail || "If an account exists, reset instructions have been sent.";
      } catch (err) {
        this.error = err.message;
      } finally {
        this.loading = false;
      }
    },
    async confirmPasswordReset(payload) {
      this.error = "";
      this.success = "";
      this.loading = true;
      try {
        const res = await this.api.request("/auth/password/reset/confirm/", {
          method: "POST",
          body: payload,
        });
        this.success = res.detail || "Password set successfully. You can now sign in.";
      } catch (err) {
        this.error = err.message;
      } finally {
        this.loading = false;
      }
    },
    async changePassword() {
      this.error = "";
      this.success = "";
      this.loading = true;
      try {
        const res = await this.api.request("/auth/password/change/", {
          method: "POST",
          body: this.passwordForm,
        });
        this.passwordForm = { old_password: "", new_password: "" };
        this.success = res.detail || "Password updated. Other sessions have been revoked.";
      } catch (err) {
        this.error = err.message;
      } finally {
        this.loading = false;
      }
    },
    async loginWithGoogleMock() {
      this.error = "";
      this.loading = true;
      try {
        const res = await this.api.request("/auth/google/", {
          method: "POST",
          body: { dev_mock: true, ...this.googleMock },
        });
        this.api.setTokens({ access: res.access, refresh: res.refresh });
        this.success = "Signed in with Google successfully.";
        await this.loadOverview();
      } catch (err) {
        this.error = err.message;
      } finally {
        this.loading = false;
      }
    },
    async initGoogleLinkButton() {
      if (
        !this.showSecurityPanel ||
        !this.overview ||
        !this.googleConfig?.enabled ||
        this.googleConfig?.dev_mock_enabled ||
        !this.googleConfig?.client_id
      ) {
        return;
      }
      if (this.overview.user?.social_providers?.includes("GOOGLE")) {
        return;
      }
      await this.$nextTick();
      const target = this.$refs.googleLinkBtn;
      if (!target) return;
      this.googleLinkError = "";
      try {
        await renderGoogleSignInButton(target, {
          clientId: this.googleConfig.client_id,
          text: "continue_with",
          size: "medium",
          onCredential: (credential) => this.linkGoogleAccountWithCredential(credential),
        });
      } catch {
        this.googleLinkError = "Google Sign-In could not be loaded (check content blockers).";
      }
    },
    async loginWithGoogleCredential(credential) {
      if (!credential || !String(credential).trim()) return;
      this.error = "";
      this.loading = true;
      try {
        const res = await this.api.request("/auth/google/", {
          method: "POST",
          body: { id_token: String(credential).trim() },
        });
        this.api.setTokens({ access: res.access, refresh: res.refresh });
        this.success = "Signed in with Google successfully.";
        await this.loadOverview();
      } catch (err) {
        this.error = err.message;
      } finally {
        this.loading = false;
      }
    },
    async linkGoogleAccountWithCredential(credential) {
      if (!credential || !String(credential).trim()) return;
      this.error = "";
      this.success = "";
      this.loading = true;
      try {
        await this.api.request("/auth/google/link/", {
          method: "POST",
          body: { id_token: String(credential).trim() },
        });
        this.success = "Google account linked successfully.";
        await this.loadOverview();
      } catch (err) {
        this.error = err.message;
      } finally {
        this.loading = false;
      }
    },
    async linkGoogleMockAccount() {
      if (!this.overview?.user?.email) return;
      this.error = "";
      this.success = "";
      this.loading = true;
      try {
        await this.api.request("/auth/google/link/", {
          method: "POST",
          body: {
            dev_mock: true,
            email: this.overview.user.email,
            first_name: this.overview.user.first_name || "",
            last_name: this.overview.user.last_name || "",
          },
        });
        this.success = "Google account linked successfully.";
        await this.loadOverview();
      } catch (err) {
        this.error = err.message;
      } finally {
        this.loading = false;
      }
    },
    async loadOverview() {
      try {
        this.overview = await this.api.request("/cabinet/overview/");
        await this.mountTopUpStripeIfNeeded();
      } catch {
        this.api.setToken(null);
        this.overview = null;
      }
    },
    async onlineCheckIn(ticketCode) {
      this.error = "";
      this.success = "";
      try {
        await this.api.request(`/cabinet/tickets/${ticketCode}/check-in/`, { method: "POST" });
        this.success = `Online check-in completed for ticket ${ticketCode}!`;
        await this.loadOverview();
      } catch (err) {
        this.error = err.message;
      }
    },
    async claimDisruptionRefund(ticketCode) {
      this.error = "";
      this.success = "";
      this.loading = true;
      try {
        const res = await this.api.request(`/cabinet/tickets/${ticketCode}/claim-refund/`, {
          method: "POST",
          idempotencyKey: generateIdempotencyKey(),
        });
        const dest =
          res.refund_destination === "stripe"
            ? "your original Stripe payment method"
            : "your Personal Cabinet balance";
        this.success = `Refund of $${res.refund_amount} initiated to ${dest} for ticket ${ticketCode}.`;
        await this.loadOverview();
      } catch (err) {
        this.error = err.message;
      } finally {
        this.loading = false;
      }
    },
    async downloadBoardingPass(ticketCode) {
      this.error = "";
      try {
        await this.api.downloadBlob(
          `/cabinet/tickets/${ticketCode}/boarding-pass.pdf`,
          `boarding-pass-${ticketCode}.pdf`
        );
      } catch (err) {
        this.error = err.message;
      }
    },
    async topUpBalance() {
      this.error = "";
      this.success = "";
      this.loading = true;
      try {
        const idemKey = generateIdempotencyKey();
        let body;
        if (this.paymentConfig.provider === "stripe") {
          if (!this.stripeInstance || !this.stripeTopUpElement) {
            throw new Error("Stripe card input is not ready yet.");
          }
          const pmRes = await this.stripeInstance.createPaymentMethod({
            type: "card",
            card: this.stripeTopUpElement,
            billing_details: { email: this.overview?.user?.email || "" },
          });
          if (pmRes.error) {
            throw new Error(pmRes.error.message || "Card verification failed.");
          }
          body = {
            amount: this.topUpAmount,
            payment_method_id: pmRes.paymentMethod.id,
          };
        } else {
          body = {
            amount: this.topUpAmount,
            card_number: "4242424242424242",
            exp_month: 12,
            exp_year: 2030,
            cvv: "424",
          };
        }

        let res;
        try {
          res = await this.api.request("/cabinet/balance/top-up/", {
            method: "POST",
            body,
            idempotencyKey: idemKey,
          });
        } catch (err) {
          if (
            this.paymentConfig.provider === "stripe" &&
            err.payload?.requires_action &&
            err.payload?.client_secret
          ) {
            const actionRes = await this.stripeInstance.handleCardAction(err.payload.client_secret);
            if (actionRes.error) {
              throw new Error(actionRes.error.message || "3DS authentication failed.");
            }
            res = await this.api.request("/cabinet/balance/top-up/", {
              method: "POST",
              body: {
                amount: this.topUpAmount,
                payment_intent_id: actionRes.paymentIntent.id,
              },
              idempotencyKey: generateIdempotencyKey(),
            });
          } else {
            throw err;
          }
        }

        this.success = `Added $${res.credited_amount} to your balance.`;
        await this.loadOverview();
      } catch (err) {
        this.error = err.message;
      } finally {
        this.loading = false;
      }
    },
    async logout() {
      this.unmountTopUpStripe();
      await this.api.logout();
      this.overview = null;
      this.success = "";
    },
  },
};
</script>
