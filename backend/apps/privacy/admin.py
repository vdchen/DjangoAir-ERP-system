from django.contrib import admin

from .models import ConsentRecord, DataSubjectRequest


@admin.register(ConsentRecord)
class ConsentRecordAdmin(admin.ModelAdmin):
    list_display = ("user", "consent_type", "policy_version", "granted", "recorded_at")
    list_filter = ("consent_type", "granted", "policy_version")
    search_fields = ("user__email",)


@admin.register(DataSubjectRequest)
class DataSubjectRequestAdmin(admin.ModelAdmin):
    list_display = ("user", "request_type", "status", "requested_at", "completed_at")
    list_filter = ("request_type", "status")
    search_fields = ("user__email",)
