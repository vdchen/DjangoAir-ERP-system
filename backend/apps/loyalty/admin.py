from django.contrib import admin

from .models import LoyaltyAccount, MilesTransaction


@admin.register(LoyaltyAccount)
class LoyaltyAccountAdmin(admin.ModelAdmin):
    list_display = ("customer_profile", "tier", "miles_balance", "lifetime_miles", "updated_at")
    list_filter = ("tier",)
    search_fields = ("customer_profile__user__email",)


@admin.register(MilesTransaction)
class MilesTransactionAdmin(admin.ModelAdmin):
    list_display = ("account", "tx_type", "miles", "booking", "created_at")
    list_filter = ("tx_type",)
