from django.urls import path

from .views import (
    StaffAirplaneStatusUpdateView,
    StaffMaintenanceCompleteView,
    StaffMaintenanceLogListCreateView,
)

urlpatterns = [
    path(
        "staff/maintenance/",
        StaffMaintenanceLogListCreateView.as_view(),
        name="staff-maintenance-list-create",
    ),
    path(
        "staff/maintenance/<uuid:pk>/complete/",
        StaffMaintenanceCompleteView.as_view(),
        name="staff-maintenance-complete",
    ),
    path(
        "staff/airplanes/<uuid:pk>/status/",
        StaffAirplaneStatusUpdateView.as_view(),
        name="staff-airplane-status-update",
    ),
]
