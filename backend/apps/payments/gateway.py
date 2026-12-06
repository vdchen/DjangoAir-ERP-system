import re
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Protocol

from django.conf import settings

STRIPE_REQUEST_TIMEOUT_SECONDS = 15


@dataclass
class GatewayResult:
    success: bool
    transaction_id: str
    card_last4: str
    failure_reason: str = ""
    provider: str = "emulated_gateway"
    requires_action: bool = False
    client_secret: str = ""


@dataclass
class RefundResult:
    success: bool
    refund_id: str
    provider: str = "emulated_gateway"
    failure_reason: str = ""


class PaymentProvider(Protocol):
    """Strategy interface implemented by all DjangoAir payment gateway adapters."""

    def charge(
        self,
        *,
        amount: Decimal,
        card_number: str = "",
        exp_month: int = 12,
        exp_year: int = 2030,
        cvv: str = "",
        cardholder_name: str = "",
        currency: str = "USD",
        idempotency_key: str | None = None,
        payment_method_id: str = "",
        payment_intent_id: str = "",
        metadata: dict[str, str] | None = None,
    ) -> GatewayResult: ...

    def refund(
        self,
        *,
        transaction_id: str,
        amount: Decimal,
        currency: str = "USD",
        idempotency_key: str | None = None,
        reason: str = "",
    ) -> RefundResult: ...


class EmulatedGatewayProvider:
    """Dev/test emulated payment processor for testing card outcomes without external APIs.

    Deterministic test cards:
    - Ending in '0002': Declined by issuer
    - Ending in '9995': Insufficient funds
    - Any other 13-19 digit card (e.g., 4242 4242 4242 4242): Approved
    """

    def charge(
        self,
        *,
        amount: Decimal,
        card_number: str = "",
        exp_month: int = 12,
        exp_year: int = 2030,
        cvv: str = "",
        cardholder_name: str = "",
        currency: str = "USD",
        idempotency_key: str | None = None,
        payment_method_id: str = "",
        payment_intent_id: str = "",
        metadata: dict[str, str] | None = None,
    ) -> GatewayResult:
        digits = re.sub(r"\D", "", card_number or "")
        tx_id = f"TXN-{secrets.token_hex(6).upper()}"

        if len(digits) < 13 or len(digits) > 19:
            return GatewayResult(
                success=False,
                transaction_id=tx_id,
                card_last4=digits[-4:] if len(digits) >= 4 else "0000",
                failure_reason="Invalid card number length.",
            )

        now = datetime.now(UTC)
        month = int(exp_month)
        year = int(exp_year)
        if not (1 <= month <= 12) or (year, month) < (now.year, now.month):
            return GatewayResult(
                success=False,
                transaction_id=tx_id,
                card_last4=digits[-4:],
                failure_reason="Card expiration date is invalid or expired.",
            )

        if not re.fullmatch(r"\d{3,4}", str(cvv or "")):
            return GatewayResult(
                success=False,
                transaction_id=tx_id,
                card_last4=digits[-4:],
                failure_reason="Invalid CVV security code.",
            )

        last4 = digits[-4:]
        if last4 == "0002":
            return GatewayResult(
                success=False,
                transaction_id=tx_id,
                card_last4=last4,
                failure_reason="Card declined by issuing bank.",
            )
        if last4 == "9995":
            return GatewayResult(
                success=False,
                transaction_id=tx_id,
                card_last4=last4,
                failure_reason="Insufficient funds on card.",
            )

        return GatewayResult(
            success=True,
            transaction_id=tx_id,
            card_last4=last4,
        )

    def refund(
        self,
        *,
        transaction_id: str,
        amount: Decimal,
        currency: str = "USD",
        idempotency_key: str | None = None,
        reason: str = "",
    ) -> RefundResult:
        return RefundResult(
            success=True,
            refund_id=f"EMU-RFD-{secrets.token_hex(6).upper()}",
            provider="emulated_gateway",
        )


def _extract_stripe_card_last4(intent: dict) -> str:
    """Read actual card last4 from expanded latest_charge or payment_method details."""
    latest_charge = intent.get("latest_charge")
    if isinstance(latest_charge, dict):
        pm_details = latest_charge.get("payment_method_details") or {}
        card = pm_details.get("card") or {}
        if card.get("last4"):
            return str(card["last4"])[:4]
    charges = intent.get("charges")
    if isinstance(charges, dict):
        data = charges.get("data") or []
        if data and isinstance(data[0], dict):
            card = (data[0].get("payment_method_details") or {}).get("card") or {}
            if card.get("last4"):
                return str(card["last4"])[:4]
    pm = intent.get("payment_method")
    if isinstance(pm, dict):
        card = pm.get("card") or {}
        if card.get("last4"):
            return str(card["last4"])[:4]
    return ""


class StripeGatewayProvider:
    """PCI-DSS SAQ-A Stripe PaymentIntents adapter accepting tokenized pm_/pi_ IDs only.

    Never accepts raw PAN/CVV and enforces an explicit 15-second HTTP timeout.
    """

    def __init__(self, api_key: str | None = None, timeout: int = STRIPE_REQUEST_TIMEOUT_SECONDS):
        self.api_key = (
            api_key if api_key is not None else getattr(settings, "STRIPE_SECRET_KEY", "")
        ).strip()
        self.timeout = timeout

    def _configure_http_client(self, stripe_mod) -> None:
        if hasattr(stripe_mod, "RequestsClient"):
            stripe_mod.default_http_client = stripe_mod.RequestsClient(timeout=self.timeout)

    def create_payment_intent(
        self,
        *,
        amount: Decimal,
        currency: str = "USD",
        metadata: dict | None = None,
        description: str = "DjangoAir payment",
        idempotency_key: str | None = None,
    ) -> dict:
        import stripe

        if not self.api_key:
            raise ValueError("Stripe gateway is not configured (missing STRIPE_SECRET_KEY).")
        self._configure_http_client(stripe)
        cents = int((Decimal(amount) * 100).quantize(Decimal("1")))
        params: dict = {
            "amount": cents,
            "currency": currency.lower(),
            "automatic_payment_methods": {"enabled": True, "allow_redirects": "never"},
            "description": description,
            "metadata": metadata or {},
        }
        if idempotency_key:
            params["idempotency_key"] = idempotency_key
        intent = stripe.PaymentIntent.create(api_key=self.api_key, **params)
        return {
            "payment_intent_id": str(intent.get("id", "")),
            "client_secret": str(intent.get("client_secret", "")),
            "status": str(intent.get("status", "")),
        }

    def verify_payment_intent(
        self,
        *,
        payment_intent_id: str,
        expected_amount: Decimal,
        expected_currency: str = "USD",
        expected_purpose: str | None = None,
        expected_booking_reference: str | None = None,
        expected_user_id: str | None = None,
    ) -> GatewayResult:
        import stripe

        fallback_tx = payment_intent_id or f"STRIPE-ERR-{secrets.token_hex(5).upper()}"
        if not self.api_key:
            return GatewayResult(
                success=False,
                transaction_id=fallback_tx,
                card_last4="",
                failure_reason="Stripe gateway is not configured (missing STRIPE_SECRET_KEY).",
                provider="stripe",
            )
        if not payment_intent_id.startswith("pi_"):
            return GatewayResult(
                success=False,
                transaction_id=fallback_tx,
                card_last4="",
                failure_reason="Invalid Stripe payment_intent_id (expected 'pi_*').",
                provider="stripe",
            )
        self._configure_http_client(stripe)
        try:
            intent = stripe.PaymentIntent.retrieve(
                payment_intent_id,
                api_key=self.api_key,
                expand=["latest_charge", "payment_method"],
            )
        except stripe.StripeError as exc:
            return GatewayResult(
                success=False,
                transaction_id=fallback_tx,
                card_last4="",
                failure_reason=f"Stripe gateway error: {exc.user_message or str(exc)}",
                provider="stripe",
            )

        intent_id = str(intent.get("id", fallback_tx))
        intent_status = str(intent.get("status", ""))
        last4 = _extract_stripe_card_last4(intent)
        expected_cents = int((Decimal(expected_amount) * 100).quantize(Decimal("1")))
        received_cents = intent.get("amount_received")
        if received_cents is None:
            received_cents = intent.get("amount")
        intent_currency = str(intent.get("currency", expected_currency)).lower()

        if intent_status == "requires_action":
            return GatewayResult(
                success=False,
                transaction_id=intent_id,
                card_last4=last4,
                failure_reason="Additional 3DS authentication required (requires_action).",
                provider="stripe",
                requires_action=True,
                client_secret=str(intent.get("client_secret", "")),
            )
        if intent_status != "succeeded":
            return GatewayResult(
                success=False,
                transaction_id=intent_id,
                card_last4=last4,
                failure_reason=f"Stripe PaymentIntent status: {intent_status or 'unknown'}",
                provider="stripe",
            )
        if received_cents is not None and int(received_cents) != expected_cents:
            return GatewayResult(
                success=False,
                transaction_id=intent_id,
                card_last4=last4,
                failure_reason="Stripe PaymentIntent amount mismatch.",
                provider="stripe",
            )
        if intent_currency != expected_currency.lower():
            return GatewayResult(
                success=False,
                transaction_id=intent_id,
                card_last4=last4,
                failure_reason="Stripe PaymentIntent currency mismatch.",
                provider="stripe",
            )

        # SEC-1/SEC-3: Enforce PaymentIntent metadata binding whenever metadata is present on Stripe
        raw_meta = intent.get("metadata")
        intent_meta = raw_meta if isinstance(raw_meta, dict) else {}
        if expected_purpose and intent_meta.get("purpose"):
            if str(intent_meta["purpose"]).strip().upper() != expected_purpose.strip().upper():
                return GatewayResult(
                    success=False,
                    transaction_id=intent_id,
                    card_last4=last4,
                    failure_reason="Stripe PaymentIntent purpose mismatch.",
                    provider="stripe",
                )
        if expected_booking_reference and intent_meta.get("booking_reference"):
            if (
                str(intent_meta["booking_reference"]).strip().upper()
                != expected_booking_reference.strip().upper()
            ):
                return GatewayResult(
                    success=False,
                    transaction_id=intent_id,
                    card_last4=last4,
                    failure_reason="Stripe PaymentIntent does not match this booking.",
                    provider="stripe",
                )
        if expected_user_id and intent_meta.get("user_id"):
            if str(intent_meta["user_id"]).strip() != str(expected_user_id).strip():
                return GatewayResult(
                    success=False,
                    transaction_id=intent_id,
                    card_last4=last4,
                    failure_reason="Stripe PaymentIntent does not belong to this user.",
                    provider="stripe",
                )

        return GatewayResult(
            success=True,
            transaction_id=intent_id,
            card_last4=last4,
            provider="stripe",
        )

    def charge(
        self,
        *,
        amount: Decimal,
        card_number: str = "",
        exp_month: int = 12,
        exp_year: int = 2030,
        cvv: str = "",
        cardholder_name: str = "",
        currency: str = "USD",
        idempotency_key: str | None = None,
        payment_method_id: str = "",
        payment_intent_id: str = "",
        metadata: dict[str, str] | None = None,
    ) -> GatewayResult:
        import stripe

        fallback_tx = f"STRIPE-ERR-{secrets.token_hex(5).upper()}"
        if payment_intent_id:
            meta = metadata or {}
            return self.verify_payment_intent(
                payment_intent_id=payment_intent_id,
                expected_amount=amount,
                expected_currency=currency,
                expected_purpose=meta.get("purpose"),
                expected_booking_reference=meta.get("booking_reference"),
                expected_user_id=meta.get("user_id"),
            )

        # PCI-DSS C-5: Never map raw PAN strings to pm_card_visa — require a Stripe pm_* token
        pm_token = (payment_method_id or "").strip()
        if not pm_token and (card_number or "").strip().startswith("pm_"):
            pm_token = card_number.strip()

        if not pm_token or not pm_token.startswith("pm_"):
            return GatewayResult(
                success=False,
                transaction_id=fallback_tx,
                card_last4="",
                failure_reason=(
                    "Raw card numbers are not accepted when PAYMENT_PROVIDER=stripe. "
                    "Tokenize the card with Stripe Elements (pm_* or pi_*)."
                ),
                provider="stripe",
            )

        if not self.api_key:
            return GatewayResult(
                success=False,
                transaction_id=fallback_tx,
                card_last4="",
                failure_reason="Stripe gateway is not configured (missing STRIPE_SECRET_KEY).",
                provider="stripe",
            )

        self._configure_http_client(stripe)
        cents = int((Decimal(amount) * 100).quantize(Decimal("1")))
        params: dict = {
            "amount": cents,
            "currency": currency.lower(),
            "payment_method": pm_token,
            "confirm": True,
            "automatic_payment_methods": {"enabled": True, "allow_redirects": "never"},
            "description": f"DjangoAir payment ({cardholder_name or 'Customer'})",
            "expand": ["latest_charge", "payment_method"],
        }
        if metadata:
            params["metadata"] = metadata
        if idempotency_key:
            params["idempotency_key"] = idempotency_key

        try:
            intent = stripe.PaymentIntent.create(api_key=self.api_key, **params)
        except stripe.CardError as exc:
            return GatewayResult(
                success=False,
                transaction_id=fallback_tx,
                card_last4="",
                failure_reason=exc.user_message or str(exc),
                provider="stripe",
            )
        except stripe.StripeError as exc:
            return GatewayResult(
                success=False,
                transaction_id=fallback_tx,
                card_last4="",
                failure_reason=f"Stripe gateway error: {exc.user_message or str(exc)}",
                provider="stripe",
            )

        intent_id = str(intent.get("id", fallback_tx))
        intent_status = str(intent.get("status", ""))
        last4 = _extract_stripe_card_last4(intent)
        if intent_status == "succeeded":
            return GatewayResult(
                success=True,
                transaction_id=intent_id,
                card_last4=last4,
                provider="stripe",
            )
        if intent_status == "requires_action":
            return GatewayResult(
                success=False,
                transaction_id=intent_id,
                card_last4=last4,
                failure_reason="Stripe PaymentIntent status: requires_action",
                provider="stripe",
                requires_action=True,
                client_secret=str(intent.get("client_secret", "")),
            )
        return GatewayResult(
            success=False,
            transaction_id=intent_id,
            card_last4=last4,
            failure_reason=f"Stripe PaymentIntent status: {intent_status or 'unknown'}",
            provider="stripe",
        )

    def refund(
        self,
        *,
        transaction_id: str,
        amount: Decimal,
        currency: str = "USD",
        idempotency_key: str | None = None,
        reason: str = "",
    ) -> RefundResult:
        import stripe

        if not self.api_key:
            return RefundResult(
                success=False,
                refund_id="",
                provider="stripe",
                failure_reason="Stripe gateway is not configured (missing STRIPE_SECRET_KEY).",
            )
        if not transaction_id or not transaction_id.startswith("pi_"):
            return RefundResult(
                success=False,
                refund_id="",
                provider="stripe",
                failure_reason=f"Cannot refund non-PaymentIntent transaction '{transaction_id}'.",
            )

        cents = int((Decimal(amount) * 100).quantize(Decimal("1")))
        if cents <= 0:
            return RefundResult(
                success=False,
                refund_id="",
                provider="stripe",
                failure_reason="Refund amount must be positive.",
            )

        self._configure_http_client(stripe)
        params: dict = {
            "payment_intent": transaction_id,
            "amount": cents,
            "reason": "requested_by_customer",
        }
        if reason:
            params["metadata"] = {"reason": reason[:200]}
        if idempotency_key:
            params["idempotency_key"] = idempotency_key

        try:
            refund_obj = stripe.Refund.create(api_key=self.api_key, **params)
        except stripe.StripeError as exc:
            return RefundResult(
                success=False,
                refund_id="",
                provider="stripe",
                failure_reason=f"Stripe refund error: {exc.user_message or str(exc)}",
            )

        refund_id = str(refund_obj.get("id", ""))
        refund_status = str(refund_obj.get("status", ""))
        if refund_status in ("succeeded", "pending"):
            return RefundResult(
                success=True,
                refund_id=refund_id,
                provider="stripe",
            )
        return RefundResult(
            success=False,
            refund_id=refund_id,
            provider="stripe",
            failure_reason=f"Stripe Refund status: {refund_status or 'unknown'}",
        )


def get_payment_provider(provider_name: str | None = None) -> PaymentProvider:
    """Factory returning the configured PaymentProvider strategy."""
    selected = (
        provider_name
        if provider_name is not None
        else getattr(settings, "PAYMENT_PROVIDER", "emulated")
    ).strip().lower()
    if selected == "stripe":
        return StripeGatewayProvider()
    return EmulatedGatewayProvider()
