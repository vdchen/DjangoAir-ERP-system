from django.contrib import admin

from .models import CrewMember, FlightCrewAssignment


@admin.register(CrewMember)
class CrewMemberAdmin(admin.ModelAdmin):
    list_display = ("employee_code", "full_name", "role", "license_number", "is_active")
    list_filter = ("role", "is_active")
    search_fields = ("employee_code", "first_name", "last_name", "license_number")


@admin.register(FlightCrewAssignment)
class FlightCrewAssignmentAdmin(admin.ModelAdmin):
    list_display = ("flight", "crew_member", "assigned_role", "assigned_at")
    list_filter = ("assigned_role",)
