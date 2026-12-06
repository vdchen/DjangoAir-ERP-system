<template>
  <div class="d-flex flex-column min-vh-100">
    <header class="da-navbar py-3 mb-4">
      <div class="container d-flex flex-wrap justify-content-between align-items-center gap-3">
        <div class="d-flex align-items-center gap-2">
          <a href="/staff/" class="da-brand fs-4">
            <span class="da-brand-mark" aria-hidden="true">
              <svg width="18" height="18" viewBox="0 0 24 24" fill="currentColor">
                <path d="M21 16v-2l-8-5V3.5c0-.83-.67-1.5-1.5-1.5S10 2.67 10 3.5V9l-8 5v2l8-2.5V19l-2 1.5V22l3.5-1 3.5 1v-1.5L13 19v-5.5l8 2.5z" />
              </svg>
            </span>
            <span>DjangoAir Operations</span>
          </a>
          <span class="badge text-bg-warning text-dark">Staff Portal</span>
        </div>

        <div class="d-flex align-items-center flex-wrap gap-2">
          <span v-if="user" class="text-white small me-2">
            {{ user.email }} &bull;
            <strong class="text-warning">{{ roleLabel(user.role) }}</strong>
          </span>
          <a href="/" class="btn da-nav-btn btn-outline-light">Customer Site</a>
          <button v-if="user" class="btn da-nav-btn btn-outline-danger" @click="logout">Sign Out</button>
        </div>
      </div>
    </header>

    <main class="container pb-5 flex-grow-1">
      <!-- Staff Login -->
      <div v-if="!user" class="row justify-content-center py-3">
        <div class="col-md-5">
          <div class="da-card p-4 p-md-5">
            <div class="small text-uppercase fw-bold text-primary mb-1" style="letter-spacing: 0.08em;">
              Airport Operations Access
            </div>
            <h1 class="h4 fw-bold mb-2">Staff Sign In</h1>
            <p class="text-muted small mb-4">
              Access is enforced by ascending role hierarchy: Gate Manager &lt; Check-in Manager &lt; Supervisor.
            </p>

            <div v-if="error" class="alert alert-danger py-2 small">{{ error }}</div>

            <form @submit.prevent="login">
              <div class="mb-3">
                <label for="staff-email" class="form-label fw-semibold small">Staff Email</label>
                <input id="staff-email" v-model="loginForm.email" type="email" class="form-control" required />
              </div>
              <div class="mb-3">
                <label for="staff-password" class="form-label fw-semibold small">Password</label>
                <input id="staff-password" v-model="loginForm.password" type="password" class="form-control" required />
              </div>
              <button id="staff-login-btn" type="submit" class="btn da-btn-primary w-100 py-2 mb-3" :disabled="loading">
                {{ loading ? "Authenticating..." : "Sign In to Operations" }}
              </button>
            </form>

            <div v-if="demoRoles.length" class="border-top pt-3">
              <small class="text-muted d-block mb-2 fw-semibold">Quick-Fill Demo Staff Roles (Dev Only):</small>
              <div class="d-grid gap-2">
                <button
                  v-for="role in demoRoles"
                  :key="role.email"
                  type="button"
                  class="btn btn-sm"
                  :class="role.variant"
                  @click="fillRole(role.email, role.password)"
                >
                  {{ role.label }}
                </button>
              </div>
            </div>
            <div v-else id="staff-authorized-notice" class="border-top pt-3 small text-muted">
              <div class="fw-semibold text-dark mb-1">Authorized Operations Personnel Only</div>
              <p class="mb-0">
                Live staff credentials are kept private to protect active airport operations.
                For local evaluation, run the Docker Compose stack documented in the project
                <a
                  href="https://github.com/vdchen/DjangoAir-ERP-system#dev-only-seeded-demo-credentials--emulated-test-cards"
                  target="_blank"
                  rel="noopener"
                >README</a>, or contact the system administrator for a guided walkthrough.
              </p>
            </div>
          </div>
        </div>
      </div>

      <!-- Role-Gated Operations Workspace -->
      <div v-else>
        <ul class="nav da-staff-tabs mb-4 gap-2" role="tablist">
          <li v-if="user.staff_rank >= 1" class="nav-item">
            <button
              class="nav-link"
              :class="{ active: activeTab === 'gate' }"
              @click="activeTab = 'gate'"
            >
              Gate Boarding (L1+)
            </button>
          </li>
          <li v-if="user.staff_rank >= 2" class="nav-item">
            <button
              class="nav-link"
              :class="{ active: activeTab === 'checkin' }"
              @click="activeTab = 'checkin'"
            >
              Check-in &amp; Luggage Counter (L2+)
            </button>
          </li>
          <li v-if="user.staff_rank >= 3" class="nav-item">
            <button
              class="nav-link"
              :class="{ active: activeTab === 'supervisor' }"
              @click="activeTab = 'supervisor'"
            >
              Supervisor Control (L3)
            </button>
          </li>
        </ul>

        <GatePanel v-if="activeTab === 'gate'" :api="api" />
        <CheckInPanel v-if="activeTab === 'checkin' && user.staff_rank >= 2" :api="api" />
        <SupervisorPanel v-if="activeTab === 'supervisor' && user.staff_rank >= 3" :api="api" />
      </div>
    </main>

    <footer class="da-footer py-3 mt-auto">
      <div class="container d-flex flex-wrap justify-content-between align-items-center gap-2">
        <span>DjangoAir Staff Operations &bull; Hierarchical RBAC Control Deck</span>
        <div class="d-flex flex-wrap gap-3">
          <a href="/api/v1/docs/" target="_blank" rel="noopener">API Docs</a>
          <a href="/">Customer Booking</a>
        </div>
      </div>
    </footer>
  </div>
</template>

<script>
import { createApiClient } from "../shared/api";
import GatePanel from "./components/GatePanel.vue";
import CheckInPanel from "./components/CheckInPanel.vue";
import SupervisorPanel from "./components/SupervisorPanel.vue";

const DEMO_STAFF_ROLES =
  typeof __ENABLE_DEMO_CREDS__ !== "undefined" && __ENABLE_DEMO_CREDS__
    ? [
        {
          label: "Level 1 — Gate Manager (gate@djangoair.local)",
          email: "gate@djangoair.local",
          password: ["Gate", "123!"].join(""),
          variant: "btn-outline-secondary",
        },
        {
          label: "Level 2 — Check-in Manager (checkin@djangoair.local)",
          email: "checkin@djangoair.local",
          password: ["Checkin", "123!"].join(""),
          variant: "btn-outline-primary",
        },
        {
          label: "Level 3 — Supervisor (supervisor@djangoair.local)",
          email: "supervisor@djangoair.local",
          password: ["Supervisor", "123!"].join(""),
          variant: "btn-outline-dark",
        },
      ]
    : [];

export default {
  name: "StaffApp",
  components: { GatePanel, CheckInPanel, SupervisorPanel },
  data() {
    return {
      api: createApiClient("djangoair_staff_token"),
      demoRoles: DEMO_STAFF_ROLES,
      user: null,
      activeTab: "gate",
      loading: false,
      error: "",
      loginForm: { email: "", password: "" },
    };
  },
  async mounted() {
    if (this.api.getToken()) {
      await this.loadMe();
    }
  },
  methods: {
    roleLabel(role) {
      const labels = {
        GATE_MANAGER: "Gate Manager (L1)",
        CHECKIN_MANAGER: "Check-in Manager (L2)",
        SUPERVISOR: "Supervisor (L3)",
      };
      return labels[role] || role;
    },
    fillRole(email, password) {
      this.loginForm.email = email;
      this.loginForm.password = password;
    },
    async login() {
      this.error = "";
      this.loading = true;
      try {
        const res = await this.api.request("/auth/login/", {
          method: "POST",
          body: this.loginForm,
        });
        if (!res.user || res.user.staff_rank < 1) {
          this.error = "This portal is restricted to airline staff roles.";
          return;
        }
        this.api.setTokens({ access: res.access, refresh: res.refresh });
        this.user = res.user;
        this.selectDefaultTab();
      } catch (err) {
        this.error = err.message;
      } finally {
        this.loading = false;
      }
    },
    async loadMe() {
      try {
        const me = await this.api.request("/auth/me/");
        if (me.staff_rank >= 1) {
          this.user = me;
          this.selectDefaultTab();
        } else {
          this.api.setToken(null);
        }
      } catch {
        this.api.setToken(null);
      }
    },
    selectDefaultTab() {
      if (this.user.staff_rank >= 3) this.activeTab = "supervisor";
      else if (this.user.staff_rank >= 2) this.activeTab = "checkin";
      else this.activeTab = "gate";
    },
    async logout() {
      await this.api.logout();
      this.user = null;
    },
  },
};
</script>
