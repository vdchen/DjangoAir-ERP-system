import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone

from apps.fleet.models import Airplane


class MaintenanceCheckType(models.TextChoices):
    A_CHECK = "A_CHECK", "A-Check (Routine Line)"
    B_CHECK = "B_CHECK", "B-Check (Intermediate)"
    UNSCHEDULED = "UNSCHEDULED", "Unscheduled Repair"
    SAFETY_INSPECTION = "SAFETY_INSPECTION", "Safety Inspection"


class MaintenanceSeverity(models.TextChoices):
    ROUTINE = "ROUTINE", "Routine"
    MAJOR = "MAJOR", "Major"
    AOG_CRITICAL = "AOG_CRITICAL", "AOG Critical (Grounds Aircraft)"


class MaintenanceStatus(models.TextChoices):
    SCHEDULED = "SCHEDULED", "Scheduled"
    IN_PROGRESS = "IN_PROGRESS", "In Progress"
    COMPLETED = "COMPLETED", "Completed"


class MaintenanceLog(models.Model):
    """Aircraft maintenance log controlling operational airworthiness and grounded-fleet checks."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    airplane = models.ForeignKey(
        Airplane, on_delete=models.CASCADE, related_name="maintenance_logs"
    )
    check_type = models.CharField(
        max_length=24, choices=MaintenanceCheckType.choices, default=MaintenanceCheckType.A_CHECK
    )
    severity = models.CharField(
        max_length=20, choices=MaintenanceSeverity.choices, default=MaintenanceSeverity.ROUTINE
    )
    status = models.CharField(
        max_length=20,
        choices=MaintenanceStatus.choices,
        default=MaintenanceStatus.IN_PROGRESS,
        db_index=True,
    )
    description = models.TextField()
    logged_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="logged_maintenance",
    )
    started_at = models.DateTimeField(default=timezone.now)
    completed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-started_at"]

    def __str__(self) -> str:
        return f"{self.airplane.registration_number} {self.check_type} [{self.status}]"
