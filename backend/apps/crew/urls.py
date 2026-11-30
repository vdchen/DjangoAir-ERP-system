from django.urls import path

from .views import (
    StaffCrewDetailView,
    StaffCrewListCreateView,
    StaffFlightCrewAssignmentDeleteView,
    StaffFlightCrewView,
)

urlpatterns = [
    path("staff/crew/", StaffCrewListCreateView.as_view(), name="staff-crew-list-create"),
    path("staff/crew/<uuid:pk>/", StaffCrewDetailView.as_view(), name="staff-crew-detail"),
    path("staff/flights/<uuid:flight_id>/crew/", StaffFlightCrewView.as_view(), name="staff-flight-crew"),
    path(
        "staff/flights/<uuid:flight_id>/crew/<uuid:assignment_id>/",
        StaffFlightCrewAssignmentDeleteView.as_view(),
        name="staff-flight-crew-delete",
    ),
]
