<template>
  <div v-if="loyalty" class="da-card p-4 mb-4">
    <div class="d-flex justify-content-between align-items-center flex-wrap gap-3 mb-3">
      <div>
        <div class="small text-uppercase fw-bold text-muted" style="letter-spacing: 0.06em;">
          DjangoAir SkyMiles Frequent Flyer
        </div>
        <div class="d-flex align-items-center gap-2 mt-1">
          <span class="badge fs-6" :class="tierBadgeClass(loyalty.tier)">{{ loyalty.tier }} TIER</span>
          <span class="small text-muted">{{ loyalty.earn_multiplier }}x miles multiplier</span>
        </div>
      </div>
      <div class="text-md-end">
        <div class="small text-muted">Available Miles</div>
        <div class="fs-3 fw-bold text-primary" style="font-family: 'JetBrains Mono', monospace;">
          {{ Number(loyalty.miles_balance).toLocaleString() }} <span class="fs-6 fw-normal">mi</span>
        </div>
        <div class="small text-muted">
          Redeemable value: ~${{ (loyalty.miles_balance / loyalty.miles_per_dollar_redeem).toFixed(2) }}
        </div>
      </div>
    </div>

    <div class="mb-3">
      <div class="d-flex justify-content-between small text-muted mb-1">
        <span>Lifetime Miles: <strong>{{ Number(loyalty.lifetime_miles).toLocaleString() }}</strong></span>
        <span v-if="loyalty.next_tier">
          {{ Number(loyalty.miles_to_next_tier).toLocaleString() }} mi to <strong>{{ loyalty.next_tier }}</strong>
        </span>
        <span v-else class="text-success fw-semibold">Top Platinum Status Achieved</span>
      </div>
      <div class="progress" style="height: 8px;">
        <div
          class="progress-bar bg-primary"
          role="progressbar"
          :style="{ width: progressPct + '%' }"
        ></div>
      </div>
    </div>

    <div v-if="loyalty.recent_transactions && loyalty.recent_transactions.length">
      <div class="small fw-semibold text-muted mb-2">Recent Miles Activity</div>
      <div class="list-group list-group-flush small">
        <div
          v-for="tx in loyalty.recent_transactions.slice(0, 4)"
          :key="tx.id"
          class="list-group-item px-0 py-1 d-flex justify-content-between align-items-center"
        >
          <span>{{ tx.description }}</span>
          <span
            class="fw-bold"
            :class="tx.miles >= 0 ? 'text-success' : 'text-danger'"
            style="font-family: 'JetBrains Mono', monospace;"
          >
            {{ tx.miles >= 0 ? "+" : "" }}{{ Number(tx.miles).toLocaleString() }} mi
          </span>
        </div>
      </div>
    </div>
  </div>
</template>

<script>
export default {
  name: "LoyaltyCard",
  props: {
    api: { type: Object, required: true },
  },
  data() {
    return {
      loyalty: null,
    };
  },
  computed: {
    progressPct() {
      if (!this.loyalty) return 0;
      if (!this.loyalty.next_tier) return 100;
      const total = this.loyalty.lifetime_miles + this.loyalty.miles_to_next_tier;
      return total > 0 ? Math.min(100, Math.round((this.loyalty.lifetime_miles / total) * 100)) : 0;
    },
  },
  async mounted() {
    await this.loadLoyalty();
  },
  methods: {
    tierBadgeClass(tier) {
      const map = {
        BRONZE: "text-bg-secondary",
        SILVER: "text-bg-info text-dark",
        GOLD: "text-bg-warning text-dark",
        PLATINUM: "text-bg-dark",
      };
      return map[tier] || "text-bg-secondary";
    },
    async loadLoyalty() {
      try {
        this.loyalty = await this.api.request("/loyalty/me/");
      } catch (_err) {
        this.loyalty = null;
      }
    },
  },
};
</script>
