import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone


class ConsentType(models.TextChoices):
    PRIVACY_POLICY = "PRIVACY_POLICY", "Privacy Policy"
    TERMS_OF_SERVICE = "TERMS_OF_SERVICE", "Terms of Service"
    MARKETING_EMAILS = "MARKETING_EMAILS", "Marketing Emails"
    AI_COPILOT_PROCESSING = "AI_COPILOT_PROCESSING", "AI Copilot Processing"


class ConsentRecord(models.Model):
    """Immutable append-only GDPR consent & privacy notice audit ledger."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="consent_records"
    )
    consent_type = models.CharField(
        max_length=40, choices=ConsentType.choices, db_index=True
    )
    policy_version = models.CharField(max_length=32, default="2026.1")
    granted = models.BooleanField()
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.CharField(max_length=255, blank=True)
    recorded_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ["-recorded_at"]

    def __str__(self) -> str:
        state = "GRANTED" if self.granted else "WITHDRAWN"
        return f"{self.user_id} {self.consent_type} v{self.policy_version} ({state})"


class DataSubjectRequestType(models.TextChoices):
    ACCESS_EXPORT = "ACCESS_EXPORT", "Right of Access / Portability Export"
    ERASURE = "ERASURE", "Right to Erasure (Anonymization)"


class DataSubjectRequestStatus(models.TextChoices):
    PENDING = "PENDING", "Pending"
    COMPLETED = "COMPLETED", "Completed"
    REJECTED = "REJECTED", "Rejected"


class DataSubjectRequest(models.Model):
    """GDPR Article 15/17/20 data subject request audit trail."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="data_subject_requests",
    )
    request_type = models.CharField(
        max_length=32, choices=DataSubjectRequestType.choices, db_index=True
    )
    status = models.CharField(
        max_length=24,
        choices=DataSubjectRequestStatus.choices,
        default=DataSubjectRequestStatus.PENDING,
        db_index=True,
    )
    requested_at = models.DateTimeField(default=timezone.now, db_index=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    audit_summary = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-requested_at"]

    def __str__(self) -> str:
        return f"DSAR<{self.request_type}> [{self.status}] user={self.user_id}"
