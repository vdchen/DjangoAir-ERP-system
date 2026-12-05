from django.urls import path

from .views import (
    CabinetBalanceTopUpView,
    InvoiceDetailView,
    InvoicePdfView,
    PaymentChargeView,
    PaymentConfigView,
    PaymentCreateIntentView,
    StripeWebhookView,
)

urlpatterns = [
    path("payments/config/", PaymentConfigView.as_view(), name="payment-config"),
    path("payments/create-intent/", PaymentCreateIntentView.as_view(), name="payment-create-intent"),
    path("payments/charge/", PaymentChargeView.as_view(), name="payment-charge"),
    path("payments/webhooks/stripe/", StripeWebhookView.as_view(), name="payment-stripe-webhook"),
    path("payments/<uuid:pk>/invoice/", InvoiceDetailView.as_view(), name="payment-invoice"),
    path("payments/<uuid:pk>/invoice.pdf", InvoicePdfView.as_view(), name="payment-invoice-pdf"),
    path("cabinet/balance/top-up/", CabinetBalanceTopUpView.as_view(), name="cabinet-balance-topup"),
]
