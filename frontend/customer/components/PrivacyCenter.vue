<template>
  <div class="da-card p-4 mt-4">
    <div class="d-flex justify-content-between align-items-center flex-wrap gap-2 mb-3">
      <div>
        <span class="badge text-bg-dark me-2">GDPR &amp; Privacy</span>
        <span class="h5 fw-bold mb-0 align-middle">Privacy &amp; Data Governance Center</span>
        <div class="small text-muted mt-1">
          Manage processing consents, export your personal data (Art. 15/20), or anonymize your account (Art. 17).
        </div>
      </div>
      <span class="badge text-bg-light border text-dark">
        Policy v{{ policyVersion }}
      </span>
    </div>

    <div v-if="error" class="alert alert-danger py-2 small">{{ error }}</div>
    <div v-if="notice" class="alert alert-success py-2 small">{{ notice }}</div>

    <!-- Consent Ledger -->
    <div class="row g-3 mb-4">
      <div v-for="item in consents" :key="item.consent_type" class="col-md-6">
        <div class="border rounded p-3 h-100 d-flex justify-content-between align-items-center gap-3">
          <div>
            <div class="fw-semibold small">{{ labelFor(item.consent_type) }}</div>
            <div class="text-muted" style="font-size: 0.78rem;">
              {{ item.recorded_at ? `Updated ${formatDateTime(item.recorded_at)}` : "Not yet recorded" }}
            </div>
          </div>
          <div class="form-check form-switch m-0">
            <input
              :id="`consent-${item.consent_type.toLowerCase()}`"
              class="form-check-input"
              type="checkbox"
              role="switch"
              :checked="item.granted"
              :disabled="loading"
              @change="toggleConsent(item.consent_type, $event.target.checked)"
            />
          </div>
        </div>
      </div>
    </div>

    <!-- Right of Access & Right to Erasure Actions -->
    <div class="row g-3">
      <div class="col-md-6">
        <div class="bg-light rounded p-3 h-100 d-flex flex-column justify-content-between">
          <div>
            <h3 class="h6 fw-bold mb-1">Right of Access &amp; Portability</h3>
            <p class="small text-muted mb-3">
              Download a machine-readable JSON archive of your profile, consents, bookings, tickets, payments, and email logs.
            </p>
          </div>
          <button
            id="gdpr-export-btn"
            type="button"
            class="btn btn-outline-primary btn-sm align-self-start"
            :disabled="exporting"
            @click="exportMyData"
          >
            {{ exporting ? "Preparing JSON..." : "Download My Data (JSON)" }}
          </button>
        </div>
      </div>

      <div class="col-md-6">
        <div class="border border-danger-subtle bg-danger-subtle rounded p-3 h-100">
          <h3 class="h6 fw-bold text-danger mb-1">Right to Erasure (Anonymize Account)</h3>
          <p class="small text-muted mb-2">
            Irreversibly scrubs your name, email, passport, and contact PII while retaining anonymized financial audit rows.
          </p>
          <div v-if="!showEraseConfirm">
            <button
              id="gdpr-open-erase-btn"
              type="button"
              class="btn btn-outline-danger btn-sm"
              @click="showEraseConfirm = true"
            >
              Request Account Erasure
            </button>
          </div>
          <form v-else class="d-flex flex-column gap-2" @submit.prevent="eraseAccount">
            <input
              id="gdpr-confirm-email-input"
              v-model="confirmEmail"
              type="email"
              class="form-control form-control-sm"
              :placeholder="`Type ${userEmail} to confirm`"
              required
            />
            <div class="d-flex gap-2">
              <button
                id="gdpr-confirm-erase-btn"
                type="submit"
                class="btn btn-danger btn-sm"
                :disabled="erasing"
              >
                {{ erasing ? "Anonymizing..." : "Permanently Anonymize" }}
              </button>
              <button
                type="button"
                class="btn btn-outline-secondary btn-sm"
                @click="showEraseConfirm = false"
              >
                Cancel
              </button>
            </div>
          </form>
        </div>
      </div>
    </div>
  </div>
</template>

<script>
import { formatDateTime } from "../../shared/api";

const CONSENT_LABELS = {
  PRIVACY_POLICY: "Privacy Policy Processing",
  TERMS_OF_SERVICE: "Terms of Service",
  MARKETING_EMAILS: "Promotional & Fare Alert Emails",
  AI_COPILOT_PROCESSING: "AI Disruption Copilot Assistance",
};

export default {
  name: "PrivacyCenter",
  props: {
    api: { type: Object, required: true },
    userEmail: { type: String, required: true },
  },
  emits: ["erased"],
  data() {
    return {
      policyVersion: "2026.1",
      consents: [],
      loading: false,
      exporting: false,
      erasing: false,
      showEraseConfirm: false,
      confirmEmail: "",
      error: "",
      notice: "",
    };
  },
  async mounted() {
    await this.loadConsents();
  },
  methods: {
    formatDateTime,
    labelFor(code) {
      return CONSENT_LABELS[code] || code;
    },
    async loadConsents() {
      try {
        const res = await this.api.request("/privacy/consents/");
        this.policyVersion = res.policy_version || "2026.1";
        this.consents = res.consents || [];
      } catch (err) {
        this.error = err.message;
      }
    },
    async toggleConsent(consentType, granted) {
      this.error = "";
      this.notice = "";
      this.loading = true;
      try {
        await this.api.request("/privacy/consents/", {
          method: "POST",
          body: {
            consent_type: consentType,
            granted,
            policy_version: this.policyVersion,
          },
        });
        this.notice = `${this.labelFor(consentType)} ${granted ? "granted" : "withdrawn"} and logged.`;
        await this.loadConsents();
      } catch (err) {
        this.error = err.message;
      } finally {
        this.loading = false;
      }
    },
    async exportMyData() {
      this.error = "";
      this.notice = "";
      this.exporting = true;
      try {
        const res = await this.api.request("/privacy/export/");
        const blob = new Blob([JSON.stringify(res, null, 2)], { type: "application/json" });
        const url = window.URL.createObjectURL(blob);
        const link = document.createElement("a");
        link.href = url;
        link.download = "djangoair-dsar-export.json";
        document.body.appendChild(link);
        link.click();
        link.remove();
        window.URL.revokeObjectURL(url);
        this.notice = `Personal data export generated (DSAR ${res.dsar_id}).`;
      } catch (err) {
        this.error = err.message;
      } finally {
        this.exporting = false;
      }
    },
    async eraseAccount() {
      this.error = "";
      this.notice = "";
      this.erasing = true;
      try {
        await this.api.request("/privacy/erase/", {
          method: "POST",
          body: { confirm_email: this.confirmEmail.trim() },
        });
        this.$emit("erased");
      } catch (err) {
        this.error = err.message;
      } finally {
        this.erasing = false;
      }
    },
  },
};
</script>
