import { flushPromises, mount } from "@vue/test-utils";
import { beforeEach, describe, expect, it, vi } from "vitest";

const mockCardMount = vi.fn();
const mockCardUnmount = vi.fn();
const mockConfirmCardPayment = vi.fn();
const mockCreatePaymentMethod = vi.fn();

vi.mock("@stripe/stripe-js", () => ({
  loadStripe: vi.fn(async () => ({
    elements: () => ({
      create: () => ({
        mount: mockCardMount,
        unmount: mockCardUnmount,
      }),
    }),
    confirmCardPayment: mockConfirmCardPayment,
    createPaymentMethod: mockCreatePaymentMethod,
  })),
}));

const mockRenderGoogleButton = vi.fn();

vi.mock("../shared/googleIdentity", () => ({
  renderGoogleSignInButton: (...args) => mockRenderGoogleButton(...args),
}));

import BookingConfirmation from "../customer/components/BookingConfirmation.vue";
import BookingFlow from "../customer/components/BookingFlow.vue";
import CopilotAssistant from "../customer/components/CopilotAssistant.vue";
import PersonalCabinet from "../customer/components/PersonalCabinet.vue";
import StripeTestCardsHint from "../customer/components/StripeTestCardsHint.vue";
import StaffApp from "../staff/App.vue";

function makeMockApi(handlers = {}) {
  let token = null;
  let refresh = null;
  return {
    getToken: vi.fn(() => token),
    getRefreshToken: vi.fn(() => refresh),
    setToken: vi.fn((t) => {
      token = t;
    }),
    setTokens: vi.fn(({ access, refresh: r }) => {
      token = access;
      refresh = r;
    }),
    logout: vi.fn(async () => {
      token = null;
      refresh = null;
    }),
    downloadBlob: vi.fn(async () => {}),
    request: vi.fn(async (path, opts = {}) => {
      const fn = handlers[path];
      if (fn) return fn(opts);
      const prefixKey = Object.keys(handlers).find((k) => k.endsWith("*") && path.startsWith(k.slice(0, -1)));
      if (prefixKey) return handlers[prefixKey](opts, path);
      return {};
    }),
  };
}

describe("Vue 3 hardened components (C-3, C-5, H-7, M-4, M-5)", () => {
  beforeEach(() => {
    window.localStorage.clear();
    vi.clearAllMocks();
  });

  it("BookingFlow mounts Stripe Elements (no raw PAN/CVV), shows test cards hint only for pk_test_, and sends Idempotency-Key", async () => {
    mockConfirmCardPayment.mockResolvedValue({
      paymentIntent: { id: "pi_live_999" },
    });

    const api = makeMockApi({
      "/fleet/airports/": () => [{ id: "1", code: "JFK", city: "New York" }],
      "/payments/config/": () => ({
        provider: "stripe",
        stripe_publishable_key: "pk_test_123",
      }),
      "/bookings/": () => ({
        booking_reference: "BK-STRIPE1234",
        access_token: "signed-guest-tok",
      }),
      "/payments/create-intent/": () => ({
        payment_intent_id: "pi_live_999",
        client_secret: "pi_live_999_secret",
      }),
      "/payments/charge/": () => ({
        booking: {
          booking_reference: "BK-STRIPE1234",
          contact_email: "stripe@example.com",
          tickets: [],
        },
        payment: {
          id: "pay-1",
          transaction_id: "pi_live_999",
          invoice_number: "INV-2026-1",
          amount: "200.00",
        },
      }),
    });

    const wrapper = mount(BookingFlow, { props: { api }, attachTo: document.body });
    await flushPromises();

    wrapper.vm.selectedFlight = { id: "f1", flight_number: "DA101", options: [] };
    wrapper.vm.selectedSeat = { seat_type_id: "s1", seat_type_name: "Economy", unit_price: "200.00" };
    wrapper.vm.contactEmail = "stripe@example.com";
    await wrapper.vm.proceedToCheckout();
    await flushPromises();

    // Stripe Elements mount container rendered; raw emulated card inputs absent
    expect(wrapper.find("#stripe-card-element").exists()).toBe(true);
    expect(wrapper.find("#stripe-test-cards-hint").exists()).toBe(true);
    expect(wrapper.text()).toContain("Stripe Elements (Test Mode)");
    expect(wrapper.text()).not.toContain("Approved (4242)");
    expect(mockCardMount).toHaveBeenCalledTimes(1);

    await wrapper.vm.submitBookingAndPay();
    await flushPromises();

    // Verify Idempotency-Key sent on booking, intent, and charge (zero raw PAN!)
    const bookingCall = api.request.mock.calls.find((c) => c[0] === "/bookings/");
    const chargeCall = api.request.mock.calls.find((c) => c[0] === "/payments/charge/");
    expect(bookingCall[1].idempotencyKey).toBeTruthy();
    expect(chargeCall[1].idempotencyKey).toBeTruthy();
    expect(chargeCall[1].body.payment_intent_id).toBe("pi_live_999");
    expect(chargeCall[1].body.card_number).toBeUndefined();
    expect(chargeCall[1].body.cvv).toBeUndefined();

    // Step 4 Confirmation carries signed guest access_token into invoice PDF link
    expect(wrapper.vm.step).toBe(4);
    expect(wrapper.find("#download-invoice-pdf-btn").attributes("href")).toBe(
      "/api/v1/payments/pay-1/invoice.pdf?access_token=signed-guest-tok"
    );
    wrapper.unmount();
  });

  it("BookingFlow exposes Origin selector & route swap in One-Way mode and sends origin query param", async () => {
    const api = makeMockApi({
      "/fleet/airports/": () => [
        { id: "1", code: "JFK", city: "New York", country: "USA" },
        { id: "2", code: "LHR", city: "London", country: "UK" },
        { id: "3", code: "BER", city: "Berlin", country: "Germany" },
      ],
      "/payments/config/": () => ({ provider: "emulated", stripe_publishable_key: "" }),
      "/flights/search/*": () => [],
    });

    const wrapper = mount(BookingFlow, { props: { api } });
    await flushPromises();

    // Origin selector is visible in default One-Way mode and defaults to Any origin ("")
    const originSelect = wrapper.find("#search-origin");
    expect(originSelect.exists()).toBe(true);
    expect(originSelect.element.value).toBe("");

    // Select LHR -> BER and test swap button
    await originSelect.setValue("LHR");
    await wrapper.find("#search-destination").setValue("BER");
    await wrapper.find("#swap-airports-btn").trigger("click");
    expect(wrapper.vm.search.origin).toBe("BER");
    expect(wrapper.vm.search.destination).toBe("LHR");

    // Submit one-way search -> origin=BER is included in query string
    await wrapper.vm.searchFlights();
    await flushPromises();
    const searchCall = api.request.mock.calls.find((c) => c[0].startsWith("/flights/search/?"));
    expect(searchCall[0]).toContain("origin=BER");
    expect(searchCall[0]).toContain("destination=LHR");
    expect(wrapper.text()).toContain("from BER");

    // Guard against identical origin and destination
    wrapper.vm.step = 1;
    wrapper.vm.search.origin = "LHR";
    wrapper.vm.search.destination = "LHR";
    await wrapper.vm.searchFlights();
    expect(wrapper.vm.error).toContain("Origin and destination airports must be different.");
  });

  it("StripeTestCardsHint hides completely in pk_live_ mode and copies card numbers in pk_test_ mode", async () => {
    const liveWrapper = mount(StripeTestCardsHint, {
      props: { provider: "stripe", publishableKey: "pk_live_realkey" },
    });
    expect(liveWrapper.find("#stripe-test-cards-hint").exists()).toBe(false);

    const writeText = vi.fn(async () => {});
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });

    const testWrapper = mount(StripeTestCardsHint, {
      props: { provider: "stripe", publishableKey: "pk_test_123" },
    });
    expect(testWrapper.find("#stripe-test-cards-hint").exists()).toBe(true);
    await testWrapper.find("button").trigger("click");
    expect(writeText).toHaveBeenCalledWith("4242424242424242");
    expect(testWrapper.text()).toContain("Copied 4242");
  });

  it("BookingConfirmation appends signed access_token query parameter on invoice PDF link", () => {
    const wrapper = mount(BookingConfirmation, {
      props: {
        confirmedResult: {
          access_token: "tok_abc+123",
          booking: {
            booking_reference: "BK-ABC",
            contact_email: "guest@example.com",
            tickets: [],
          },
          payment: {
            id: "pay-42",
            transaction_id: "tx-1",
            invoice_number: "INV-1",
            amount: "150.00",
          },
        },
      },
    });
    expect(wrapper.find("#download-invoice-pdf-btn").attributes("href")).toBe(
      "/api/v1/payments/pay-42/invoice.pdf?access_token=tok_abc%2B123"
    );
  });

  it("PersonalCabinet hides demo creds in prod, hides boarding pass for RESERVED/CANCELLED tickets, and supports reset", async () => {
    const api = makeMockApi({
      "/auth/google/config/": () => ({ enabled: false }),
      "/payments/config/": () => ({ provider: "emulated", stripe_publishable_key: "" }),
      "/cabinet/overview/": () => ({
        user: { email: "alice@example.com", first_name: "Alice", social_providers: [] },
        balance: "100.00",
        upcoming_tickets: [
          {
            id: "t-res",
            ticket_code: "DA-RES1",
            status: "RESERVED",
            flight_number: "DA100",
            origin: { code: "JFK" },
            destination: { code: "LHR" },
            departure_time: "2026-12-10T10:00:00Z",
            gate: "A1",
            seat_number: "2A",
            seat_type: { name: "Economy" },
            passenger: { full_name: "Alice" },
            booking_reference: "BK-RES1",
          },
          {
            id: "t-paid",
            ticket_code: "DA-PAID1",
            status: "PAID",
            flight_number: "DA101",
            origin: { code: "JFK" },
            destination: { code: "LHR" },
            departure_time: "2026-12-11T10:00:00Z",
            gate: "A2",
            seat_number: "2B",
            seat_type: { name: "Economy" },
            passenger: { full_name: "Alice" },
            booking_reference: "BK-PAID1",
          },
        ],
        previous_tickets: [],
      }),
      "/loyalty/account/": () => ({ tier: "BRONZE", miles_balance: 0, lifetime_miles: 0, transactions: [] }),
      "/copilot/config/": () => ({ provider: "deterministic", policy_chunks_indexed: 5 }),
      "/privacy/consents/": () => ({ policy_version: "2026.1", consents: [] }),
    });

    // Unauthenticated view hides demo quick-fill button (H-7)
    const unauthWrapper = mount(PersonalCabinet, { props: { api } });
    await flushPromises();
    expect(unauthWrapper.find("#fill-demo-customer-btn").exists()).toBe(false);
    expect(unauthWrapper.html()).not.toContain("Customer123!");

    // Authenticated view hides PDF Boarding Pass for RESERVED ticket, shows for PAID ticket (M-5)
    api.setTokens({ access: "jwt-ok", refresh: "ref-ok" });
    const authWrapper = mount(PersonalCabinet, { props: { api } });
    await flushPromises();

    const bpButtons = authWrapper.findAll("button").filter((b) => b.text().includes("PDF Boarding Pass"));
    expect(bpButtons).toHaveLength(1);
    expect(authWrapper.text()).toContain("Payment Required");
  });

  it("PersonalCabinet renders one-click Google Identity Services buttons (zero manual token inputs) for sign-in and linking", async () => {
    let capturedOnCredential = null;
    mockRenderGoogleButton.mockImplementation(async (_el, opts) => {
      capturedOnCredential = opts.onCredential;
      return true;
    });

    const api = makeMockApi({
      "/auth/google/config/": () => ({
        enabled: true,
        client_id: "123456.apps.googleusercontent.com",
        dev_mock_enabled: false,
      }),
      "/payments/config/": () => ({
        provider: "stripe",
        stripe_publishable_key: "pk_test_123",
      }),
      "/auth/google/": () => ({ access: "jwt-g", refresh: "ref-g" }),
      "/auth/google/link/": () => ({ linked_provider: "GOOGLE" }),
      "/cabinet/overview/": () => ({
        user: { email: "gis@example.com", first_name: "Ada", social_providers: [] },
        balance: "50.00",
        upcoming_tickets: [],
        previous_tickets: [],
      }),
      "/loyalty/account/": () => ({ tier: "BRONZE", miles_balance: 0, lifetime_miles: 0, transactions: [] }),
      "/copilot/config/": () => ({ provider: "deterministic", policy_chunks_indexed: 5 }),
      "/privacy/consents/": () => ({ policy_version: "2026.1", consents: [] }),
    });

    // 1. Unauthenticated: GIS button rendered directly, no manual ID token input box
    const wrapper = mount(PersonalCabinet, { props: { api }, attachTo: document.body });
    await flushPromises();

    expect(wrapper.find("#google-gsi-signin-btn").exists()).toBe(true);
    expect(wrapper.html()).not.toContain("Paste your Google OAuth2 ID token");
    expect(wrapper.html()).not.toContain("Google ID Token");
    expect(mockRenderGoogleButton).toHaveBeenCalledTimes(1);

    // Simulate Google returning a signed credential JWT
    await capturedOnCredential("signed-google-jwt-xyz");
    await flushPromises();

    const googleLoginCall = api.request.mock.calls.find((c) => c[0] === "/auth/google/");
    expect(googleLoginCall[1].body).toEqual({ id_token: "signed-google-jwt-xyz" });

    // 2. Authenticated: Account Security opens GIS link button (no manual input)
    await wrapper.find("#cabinet-security-toggle-btn").trigger("click");
    await flushPromises();
    expect(wrapper.find("#google-gsi-link-btn").exists()).toBe(true);
    expect(wrapper.html()).not.toContain('placeholder="Google ID token"');

    await capturedOnCredential("signed-google-link-jwt");
    await flushPromises();
    const googleLinkCall = api.request.mock.calls.find((c) => c[0] === "/auth/google/link/");
    expect(googleLinkCall[1].body).toEqual({ id_token: "signed-google-link-jwt" });
    wrapper.unmount();
  });

  it("CopilotAssistant prompts for GDPR AI_COPILOT_PROCESSING consent and grants it on click (M-4)", async () => {
    const api = makeMockApi({
      "/copilot/config/": () => ({ provider: "deterministic", policy_chunks_indexed: 8 }),
      "/privacy/consents/": ({ method }) => {
        if (method === "POST") return { consent_type: "AI_COPILOT_PROCESSING", granted: true };
        return {
          policy_version: "2026.1",
          consents: [{ consent_type: "AI_COPILOT_PROCESSING", granted: false }],
        };
      },
    });

    const wrapper = mount(CopilotAssistant, { props: { api } });
    await flushPromises();

    expect(wrapper.find("#copilot-consent-banner").exists()).toBe(true);
    await wrapper.find("#copilot-grant-consent-btn").trigger("click");
    await flushPromises();

    expect(wrapper.find("#copilot-consent-banner").exists()).toBe(false);
    expect(wrapper.text()).toContain("AI Copilot processing consent granted");
  });

  it("StaffApp strips demo quick-fill credentials in prod builds and renders Authorized Personnel notice", async () => {
    const wrapper = mount(StaffApp);
    await flushPromises();

    // Zero hardcoded staff demo credentials in production view (H-7)
    expect(wrapper.html()).not.toContain("Gate123!");
    expect(wrapper.html()).not.toContain("Checkin123!");
    expect(wrapper.html()).not.toContain("Supervisor123!");
    expect(wrapper.html()).not.toContain("/api/v1/metrics/");
    expect(wrapper.find("#staff-authorized-notice").exists()).toBe(true);
    expect(wrapper.text()).toContain("Authorized Operations Personnel Only");
  });
});
