from django.contrib import admin

from .models import Payment, PaymentRefund


@admin.register(Payment)
class PaymentAdmin(admin.ModelAdmin):
    list_display = (
        "invoice_number",
        "booking",
        "amount",
        "refunded_amount",
        "provider",
        "status",
        "paid_at",
    )
    list_filter = ("status", "provider")
    search_fields = ("invoice_number", "transaction_id", "booking__booking_reference")


@admin.register(PaymentRefund)
class PaymentRefundAdmin(admin.ModelAdmin):
    list_display = ("id", "payment", "amount", "provider", "status", "external_refund_id", "created_at")
    list_filter = ("status", "provider")
    search_fields = ("idempotency_key", "external_refund_id", "payment__transaction_id")
