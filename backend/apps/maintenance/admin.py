from django.contrib import admin

from .models import MaintenanceLog


@admin.register(MaintenanceLog)
class MaintenanceLogAdmin(admin.ModelAdmin):
    list_display = ("airplane", "check_type", "severity", "status", "started_at", "completed_at")
    list_filter = ("check_type", "severity", "status")
    search_fields = ("airplane__registration_number", "description")
