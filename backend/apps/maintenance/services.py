from http import HTTPStatus

from django.db import transaction
from django.utils import timezone

from apps.accounts.models import User
from apps.fleet.models import Airplane, AirplaneOperationalStatus
from apps.integrations.events import publish_domain_event
from apps.integrations.exceptions import DomainError, DomainNotFoundError, get_or_not_found

from .models import MaintenanceLog, MaintenanceSeverity, MaintenanceStatus


class MaintenanceActionError(DomainError):
    def __init__(self, detail: str, *, status_code: int = int(HTTPStatus.BAD_REQUEST)):
        super().__init__(detail, status_code=status_code)


def _sync_airplane_status_from_open_logs(
    airplane: Airplane, *, preserve_manual_grounding: bool = False
) -> str:
    """Derive and persist airplane operational_status from active IN_PROGRESS maintenance logs."""
    open_logs = MaintenanceLog.objects.filter(
        airplane=airplane, status=MaintenanceStatus.IN_PROGRESS
    )
    if open_logs.filter(severity=MaintenanceSeverity.AOG_CRITICAL).exists():
        desired = str(AirplaneOperationalStatus.GROUNDED)
    elif open_logs.exists():
        desired = str(AirplaneOperationalStatus.IN_MAINTENANCE)
    elif preserve_manual_grounding and airplane.operational_status == AirplaneOperationalStatus.GROUNDED:
        desired = str(AirplaneOperationalStatus.GROUNDED)
    else:
        desired = str(AirplaneOperationalStatus.ACTIVE)

    if airplane.operational_status != desired:
        airplane.operational_status = desired
        airplane.save(update_fields=["operational_status"])
    return desired


@transaction.atomic
def create_maintenance_log(
    *,
    airplane_id,
    check_type: str,
    severity: str,
    log_status: str,
    description: str,
    actor: User | None = None,
) -> MaintenanceLog:
    """Create a MaintenanceLog and atomically update aircraft airworthiness status."""
    airplane = get_or_not_found(
        Airplane.objects.select_for_update(of=("self",)),
        detail="Airplane not found.",
        pk=airplane_id,
    )
    now = timezone.now()
    log = MaintenanceLog.objects.create(
        airplane=airplane,
        check_type=check_type,
        severity=severity,
        status=log_status,
        description=description,
        logged_by=actor,
        started_at=now,
        completed_at=now if log_status == MaintenanceStatus.COMPLETED else None,
    )
    new_status = _sync_airplane_status_from_open_logs(airplane, preserve_manual_grounding=True)
    if new_status == AirplaneOperationalStatus.GROUNDED:
        publish_domain_event(
            "fleet.airplane_grounded",
            {
                "airplane_id": str(airplane.id),
                "registration_number": airplane.registration_number,
                "maintenance_log_id": str(log.id),
                "severity": severity,
            },
        )
    return log


@transaction.atomic
def complete_maintenance_log(*, log_id) -> MaintenanceLog:
    """Complete a MaintenanceLog and restore aircraft to ACTIVE following canonical Airplane -> MaintenanceLog lock order."""
    airplane_id = (
        MaintenanceLog.objects.filter(pk=log_id).values_list("airplane_id", flat=True).first()
    )
    if airplane_id is None:
        raise DomainNotFoundError("Maintenance log not found.")

    # Canonical lock order: Airplane -> MaintenanceLog (prevents deadlock with create_maintenance_log)
    airplane = get_or_not_found(
        Airplane.objects.select_for_update(of=("self",)),
        detail="Airplane not found.",
        pk=airplane_id,
    )
    log = get_or_not_found(
        MaintenanceLog.objects.select_for_update(of=("self",)),
        detail="Maintenance log not found.",
        pk=log_id,
    )
    if log.status == MaintenanceStatus.COMPLETED:
        raise MaintenanceActionError("Maintenance log is already completed.")

    log.status = MaintenanceStatus.COMPLETED
    log.completed_at = timezone.now()
    log.save(update_fields=["status", "completed_at"])

    prev_status = airplane.operational_status
    new_status = _sync_airplane_status_from_open_logs(airplane)
    if prev_status != AirplaneOperationalStatus.ACTIVE and new_status == AirplaneOperationalStatus.ACTIVE:
        publish_domain_event(
            "fleet.airplane_returned_to_service",
            {
                "airplane_id": str(airplane.id),
                "registration_number": airplane.registration_number,
                "maintenance_log_id": str(log.id),
            },
        )
    log.airplane = airplane
    return log


@transaction.atomic
def set_airplane_operational_status(*, airplane_id, operational_status: str) -> Airplane:
    """Allow a Supervisor to explicitly ground or return an aircraft to service."""
    airplane = get_or_not_found(
        Airplane.objects.select_for_update(of=("self",)),
        detail="Airplane not found.",
        pk=airplane_id,
    )
    # SEC-7: Never allow clearing GROUNDED while an AOG_CRITICAL maintenance log is still open
    if operational_status != AirplaneOperationalStatus.GROUNDED and MaintenanceLog.objects.filter(
        airplane=airplane,
        status=MaintenanceStatus.IN_PROGRESS,
        severity=MaintenanceSeverity.AOG_CRITICAL,
    ).exists():
        raise MaintenanceActionError(
            f"Cannot change {airplane.registration_number} to {operational_status} while an "
            "AOG_CRITICAL maintenance log is still IN_PROGRESS.",
            status_code=int(HTTPStatus.CONFLICT),
        )
    airplane.operational_status = operational_status
    airplane.save(update_fields=["operational_status"])
    event_name = (
        "fleet.airplane_grounded"
        if operational_status == AirplaneOperationalStatus.GROUNDED
        else "fleet.airplane_status_updated"
    )
    publish_domain_event(
        event_name,
        {
            "airplane_id": str(airplane.id),
            "registration_number": airplane.registration_number,
            "operational_status": operational_status,
        },
    )
    return airplane
