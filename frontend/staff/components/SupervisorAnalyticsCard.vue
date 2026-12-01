<template>
  <div v-if="analytics" class="da-card p-4 mb-4">
    <div class="d-flex justify-content-between align-items-center flex-wrap gap-2 mb-3">
      <div>
        <span class="badge text-bg-primary me-2">Supervisor Analytics</span>
        <span class="h5 fw-bold mb-0 align-middle">Revenue, Load Factor &amp; Operations Dashboard</span>
      </div>
      <div class="d-flex align-items-center gap-2">
        <select v-model.number="days" class="form-select form-select-sm" style="width: auto;" @change="loadAnalytics">
          <option :value="7">Last 7 days</option>
          <option :value="30">Last 30 days</option>
          <option :value="90">Last 90 days</option>
        </select>
        <button type="button" class="btn btn-outline-secondary btn-sm" @click="loadAnalytics">Refresh</button>
      </div>
    </div>

    <!-- Top KPI Grid -->
    <div class="row g-3 mb-4">
      <div class="col-6 col-lg-3">
        <div class="bg-light rounded p-3 h-100">
          <div class="small text-muted text-uppercase fw-semibold">Net Revenue</div>
          <div class="fs-4 fw-bold text-primary">${{ analytics.kpis.net_revenue }}</div>
          <div class="text-muted" style="font-size: 0.75rem;">
            Gross: ${{ analytics.kpis.gross_revenue }} &bull; Refunded: ${{ analytics.kpis.refunded_amount }}
          </div>
        </div>
      </div>
      <div class="col-6 col-lg-3">
        <div class="bg-light rounded p-3 h-100">
          <div class="small text-muted text-uppercase fw-semibold">Avg Load Factor</div>
          <div class="fs-4 fw-bold text-dark">{{ analytics.kpis.average_load_factor_pct }}%</div>
          <div class="text-muted" style="font-size: 0.75rem;">
            Crewed Flights: {{ analytics.kpis.crewed_flights_pct }}%
          </div>
        </div>
      </div>
      <div class="col-6 col-lg-3">
        <div class="bg-light rounded p-3 h-100">
          <div class="small text-muted text-uppercase fw-semibold">Luggage &amp; Ancillary</div>
          <div class="fs-4 fw-bold text-success">${{ analytics.kpis.luggage_fee_total }}</div>
          <div class="text-muted" style="font-size: 0.75rem;">
            In-Flight Options: ${{ analytics.kpis.ancillary_options_total }}
          </div>
        </div>
      </div>
      <div class="col-6 col-lg-3">
        <div class="bg-light rounded p-3 h-100">
          <div class="small text-muted text-uppercase fw-semibold">Cancellation &amp; Fleet</div>
          <div class="fs-4 fw-bold" :class="analytics.kpis.grounded_airplanes > 0 ? 'text-danger' : 'text-dark'">
            {{ analytics.kpis.cancellation_rate_pct }}%
          </div>
          <div class="text-muted" style="font-size: 0.75rem;">
            Active Fleet: {{ analytics.kpis.active_airplanes }} &bull; Grounded: {{ analytics.kpis.grounded_airplanes }}
          </div>
        </div>
      </div>
    </div>

    <!-- Route Revenue & Load Factor Table -->
    <div v-if="analytics.routes && analytics.routes.length" class="table-responsive">
      <table class="table table-sm align-middle mb-0">
        <thead>
          <tr>
            <th>Route</th>
            <th>Flights</th>
            <th>Seats Sold / Capacity</th>
            <th style="min-width: 140px;">Load Factor</th>
            <th class="text-end">Revenue</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="r in analytics.routes.slice(0, 6)" :key="r.route">
            <td class="fw-semibold da-route-code">{{ r.route }}</td>
            <td>{{ r.flights_count }}</td>
            <td class="small">{{ r.seats_sold }} / {{ r.total_capacity }}</td>
            <td>
              <div class="d-flex align-items-center gap-2">
                <div class="progress flex-grow-1" style="height: 6px;">
                  <div class="progress-bar bg-primary" :style="{ width: Math.min(100, r.load_factor_pct) + '%' }"></div>
                </div>
                <span class="small fw-semibold">{{ r.load_factor_pct }}%</span>
              </div>
            </td>
            <td class="text-end fw-semibold">${{ r.revenue }}</td>
          </tr>
        </tbody>
      </table>
    </div>
  </div>
</template>

<script>
export default {
  name: "SupervisorAnalyticsCard",
  props: {
    api: { type: Object, required: true },
  },
  data() {
    return {
      days: 30,
      analytics: null,
    };
  },
  async mounted() {
    await this.loadAnalytics();
  },
  methods: {
    async loadAnalytics() {
      try {
        this.analytics = await this.api.request(`/staff/analytics/?days=${this.days}`);
      } catch (_err) {
        this.analytics = null;
      }
    },
  },
};
</script>
