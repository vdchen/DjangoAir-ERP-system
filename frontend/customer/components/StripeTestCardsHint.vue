<template>
  <div v-if="isStripeTestMode" id="stripe-test-cards-hint" class="bg-light border rounded p-2 mt-2">
    <div class="d-flex justify-content-between align-items-center mb-1">
      <span class="small fw-semibold text-dark">Stripe Test Cards (Click to Copy)</span>
      <span class="badge text-bg-warning text-dark" style="font-size: 0.68rem;">Test Mode</span>
    </div>
    <div class="d-flex flex-wrap gap-1">
      <button
        v-for="card in visibleCards"
        :key="card.number"
        type="button"
        class="btn btn-sm py-0 px-2"
        :class="copiedNumber === card.number ? 'btn-success' : card.variant"
        style="font-size: 0.74rem;"
        @click="copyCard(card.number)"
      >
        {{ copiedNumber === card.number ? `Copied ${card.last4}` : `${card.label} · ${card.last4}` }}
      </button>
    </div>
    <div class="text-muted mt-1" style="font-size: 0.72rem;">
      Paste into Stripe above with any future MM/YY, any 3-digit CVC, and any ZIP.
    </div>
  </div>
</template>

<script>
const STRIPE_TEST_CARDS = [
  { label: "Visa Success", number: "4242424242424242", last4: "4242", variant: "btn-outline-success" },
  { label: "Declined", number: "4000000000000002", last4: "0002", variant: "btn-outline-danger" },
  { label: "Low Funds", number: "4000000000009995", last4: "9995", variant: "btn-outline-warning" },
  { label: "3D Secure", number: "4000002500003155", last4: "3155", variant: "btn-outline-primary" },
];

export default {
  name: "StripeTestCardsHint",
  props: {
    provider: { type: String, default: "emulated" },
    publishableKey: { type: String, default: "" },
    compact: { type: Boolean, default: false },
  },
  data() {
    return {
      copiedNumber: "",
      resetTimer: null,
    };
  },
  computed: {
    isStripeTestMode() {
      return this.provider === "stripe" && String(this.publishableKey || "").startsWith("pk_test_");
    },
    visibleCards() {
      return this.compact ? [STRIPE_TEST_CARDS[0], STRIPE_TEST_CARDS[3]] : STRIPE_TEST_CARDS;
    },
  },
  beforeUnmount() {
    if (this.resetTimer) {
      clearTimeout(this.resetTimer);
    }
  },
  methods: {
    async copyCard(number) {
      try {
        if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
          await navigator.clipboard.writeText(number);
        }
      } catch {
        // Clipboard permission denied or unavailable; still show visual feedback
      }
      this.copiedNumber = number;
      if (this.resetTimer) clearTimeout(this.resetTimer);
      this.resetTimer = setTimeout(() => {
        this.copiedNumber = "";
      }, 2000);
    },
  },
};
</script>
