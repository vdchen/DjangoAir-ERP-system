from django.urls import path

from .views import (
    DataSubjectRequestListView,
    PrivacyConsentsView,
    PrivacyDataExportView,
    PrivacyErasureView,
)

urlpatterns = [
    path("privacy/consents/", PrivacyConsentsView.as_view(), name="privacy-consents"),
    path("privacy/export/", PrivacyDataExportView.as_view(), name="privacy-export"),
    path("privacy/erase/", PrivacyErasureView.as_view(), name="privacy-erase"),
    path("privacy/requests/", DataSubjectRequestListView.as_view(), name="privacy-requests"),
]
