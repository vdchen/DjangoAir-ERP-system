<template>
  <div class="row justify-content-center py-2">
    <div class="col-md-5">
      <div class="da-card p-4 p-md-5">
        <div class="small text-uppercase fw-bold text-primary mb-1" style="letter-spacing: 0.08em;">
          Passenger Self-Service
        </div>
        <h1 class="h4 fw-bold mb-2">Personal Cabinet</h1>
        <p class="text-muted small mb-4">
          Sign in with your account email or Google account to manage flights, balance, online check-in, QR PDF boarding passes, and the AI Disruption Copilot.
        </p>

        <!-- One-time Password Setup / Reset Confirmation -->
        <div v-if="mode === 'reset-confirm'">
          <h2 class="h6 fw-bold mb-2">Set / Reset Your Password</h2>
          <p class="small text-muted mb-3">
            Enter a strong password (at least 8 characters, not common or purely numeric).
          </p>
          <form @submit.prevent="$emit('confirm-reset', resetConfirmForm)">
            <div class="mb-2">
              <label for="reset-uid" class="form-label small fw-semibold">Reset UID</label>
              <input id="reset-uid" v-model="resetConfirmForm.uid" type="text" class="form-control form-control-sm" required />
            </div>
            <div class="mb-2">
              <label for="reset-token" class="form-label small fw-semibold">Reset Token</label>
              <input id="reset-token" v-model="resetConfirmForm.token" type="text" class="form-control form-control-sm" required />
            </div>
            <div class="mb-3">
              <label for="reset-new-password" class="form-label small fw-semibold">New Password</label>
              <input
                id="reset-new-password"
                v-model="resetConfirmForm.new_password"
                type="password"
                minlength="8"
                class="form-control"
                required
              />
            </div>
            <button id="reset-confirm-btn" type="submit" class="btn da-btn-primary w-100 py-2 mb-2" :disabled="loading">
              {{ loading ? "Saving..." : "Set New Password" }}
            </button>
            <button type="button" class="btn btn-link btn-sm w-100" @click="mode = 'login'">
              Back to Sign In
            </button>
          </form>
        </div>

        <!-- Forgot Password Request -->
        <div v-else-if="mode === 'reset-request'">
          <h2 class="h6 fw-bold mb-2">Reset Your Password</h2>
          <p class="small text-muted mb-3">
            Enter your email address to receive a signed one-time password reset link.
          </p>
          <form @submit.prevent="$emit('request-reset', resetEmail)">
            <div class="mb-3">
              <label for="reset-request-email" class="form-label small fw-semibold">Email</label>
              <input id="reset-request-email" v-model="resetEmail" type="email" class="form-control" required />
            </div>
            <button id="reset-request-btn" type="submit" class="btn da-btn-primary w-100 py-2 mb-2" :disabled="loading">
              {{ loading ? "Sending..." : "Send Reset Link" }}
            </button>
            <button type="button" class="btn btn-link btn-sm w-100" @click="mode = 'login'">
              Back to Sign In
            </button>
          </form>
        </div>

        <!-- Standard Email/Password Sign In -->
        <div v-else>
          <form @submit.prevent="$emit('login')">
            <div class="mb-3">
              <label for="cabinet-email" class="form-label fw-semibold small">Email</label>
              <input id="cabinet-email" v-model="loginForm.email" type="email" class="form-control" required />
            </div>
            <div class="mb-2">
              <label for="cabinet-password" class="form-label fw-semibold small">Password</label>
              <input id="cabinet-password" v-model="loginForm.password" type="password" class="form-control" required />
            </div>
            <div class="text-end mb-3">
              <button
                id="forgot-password-btn"
                type="button"
                class="btn btn-link btn-sm p-0 text-decoration-none"
                @click="mode = 'reset-request'"
              >
                Forgot or setting password?
              </button>
            </div>
            <button id="cabinet-login-btn" type="submit" class="btn da-btn-primary w-100 py-2 mb-3" :disabled="loading">
              {{ loading ? "Signing in..." : "Sign In" }}
            </button>
          </form>

          <!-- Google OAuth2 Social Login -->
          <div v-if="googleConfig.enabled" class="border-top pt-3 mb-3">
            <!-- Dev Mock Picker (Development / E2E only) -->
            <div v-if="googleConfig.dev_mock_enabled">
              <button
                id="google-oauth-toggle-btn"
                type="button"
                class="btn btn-outline-dark w-100 d-flex align-items-center justify-content-center gap-2 fw-semibold"
                @click="showGooglePanel = !showGooglePanel"
              >
                <svg width="18" height="18" viewBox="0 0 48 48" aria-hidden="true">
                  <path fill="#EA4335" d="M24 9.5c3.54 0 6.71 1.22 9.21 3.6l6.85-6.85C35.9 2.38 30.47 0 24 0 14.62 0 6.51 5.38 2.56 13.22l7.98 6.19C12.43 13.72 17.74 9.5 24 9.5z" />
                  <path fill="#4285F4" d="M46.98 24.55c0-1.57-.15-3.09-.38-4.55H24v9.02h12.94c-.58 2.96-2.26 5.48-4.78 7.18l7.73 6c4.51-4.18 7.09-10.36 7.09-17.65z" />
                  <path fill="#FBBC05" d="M10.53 28.59c-.48-1.45-.76-2.99-.76-4.59s.27-3.14.76-4.59l-7.98-6.19C.92 16.46 0 20.12 0 24c0 3.88.92 7.54 2.56 10.78l7.97-6.19z" />
                  <path fill="#34A853" d="M24 48c6.48 0 11.93-2.13 15.89-5.81l-7.73-6c-2.15 1.45-4.92 2.3-8.16 2.3-6.26 0-11.57-4.22-13.47-9.91l-7.98 6.19C6.51 42.62 14.62 48 24 48z" />
                </svg>
                Continue with Google
              </button>

              <div v-if="showGooglePanel" class="bg-light border rounded p-3 mt-2">
                <div class="small fw-semibold mb-2">Simulated Google Account Picker (Dev Mode)</div>
                <form @submit.prevent="$emit('google-mock')">
                  <div class="mb-2">
                    <input
                      id="google-mock-email"
                      v-model="googleMock.email"
                      type="email"
                      class="form-control form-control-sm"
                      placeholder="traveler@gmail.com"
                      required
                    />
                  </div>
                  <div class="row g-2 mb-2">
                    <div class="col-6">
                      <input v-model="googleMock.first_name" class="form-control form-control-sm" placeholder="First name" />
                    </div>
                    <div class="col-6">
                      <input v-model="googleMock.last_name" class="form-control form-control-sm" placeholder="Last name" />
                    </div>
                  </div>
                  <button id="google-mock-submit-btn" type="submit" class="btn btn-dark btn-sm w-100" :disabled="loading">
                    Sign In with Google Account
                  </button>
                </form>
              </div>
            </div>

            <!-- Official One-Click Google Identity Services (Production / Real OAuth2) -->
            <div v-else-if="googleConfig.client_id">
              <div
                id="google-gsi-signin-btn"
                ref="googleSignInBtn"
                class="d-flex justify-content-center"
              ></div>
              <div v-if="gisLoadError" class="small text-muted text-center mt-2">
                {{ gisLoadError }}
              </div>
            </div>
          </div>

          <div v-if="showDemoFill" class="border-top pt-3 text-center">
            <small class="text-muted d-block mb-2">Want to try a seeded dev customer account?</small>
            <button id="fill-demo-customer-btn" class="btn btn-outline-secondary btn-sm" @click="$emit('fill-demo')">
              Fill Demo Customer (dev only)
            </button>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<script>
import { renderGoogleSignInButton } from "../../shared/googleIdentity";

export default {
  name: "CabinetAuthCard",
  props: {
    loginForm: { type: Object, required: true },
    googleConfig: { type: Object, required: true },
    googleMock: { type: Object, required: true },
    loading: { type: Boolean, default: false },
    showDemoFill: { type: Boolean, default: false },
    resetParams: { type: Object, default: null },
  },
  emits: [
    "login",
    "google-mock",
    "google-credential",
    "fill-demo",
    "request-reset",
    "confirm-reset",
  ],
  data() {
    return {
      showGooglePanel: false,
      gisLoadError: "",
      mode: this.resetParams ? "reset-confirm" : "login",
      resetEmail: this.loginForm.email || "",
      resetConfirmForm: {
        uid: this.resetParams?.uid || "",
        token: this.resetParams?.token || "",
        new_password: "",
      },
    };
  },
  watch: {
    resetParams(val) {
      if (val && val.uid && val.token) {
        this.resetConfirmForm.uid = val.uid;
        this.resetConfirmForm.token = val.token;
        this.mode = "reset-confirm";
      }
    },
    googleConfig: {
      deep: true,
      handler() {
        this.initGoogleButton();
      },
    },
    mode(val) {
      if (val === "login") {
        this.initGoogleButton();
      }
    },
  },
  mounted() {
    this.initGoogleButton();
  },
  methods: {
    async initGoogleButton() {
      if (
        this.mode !== "login" ||
        !this.googleConfig?.enabled ||
        this.googleConfig?.dev_mock_enabled ||
        !this.googleConfig?.client_id
      ) {
        return;
      }
      await this.$nextTick();
      const target = this.$refs.googleSignInBtn;
      if (!target) return;
      this.gisLoadError = "";
      try {
        await renderGoogleSignInButton(target, {
          clientId: this.googleConfig.client_id,
          text: "continue_with",
          onCredential: (credential) => this.$emit("google-credential", credential),
        });
      } catch {
        this.gisLoadError =
          "Google Sign-In could not be loaded (check content blockers or sign in with email).";
      }
    },
  },
};
</script>
