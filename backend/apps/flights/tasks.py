from celery import shared_task
from django.conf import settings

from .schedule import maintain_rolling_flight_schedule


@shared_task(name="flights.maintain_rolling_schedule")
def maintain_rolling_schedule_task(horizon_days: int | None = None) -> dict[str, int | bool]:
    """Celery Beat task keeping daily departures populated across the rolling horizon."""
    if not getattr(settings, "ROLLING_FLIGHT_SCHEDULE_ENABLED", True):
        return {
            "enabled": False,
            "departed_updated": 0,
            "created_flights": 0,
            "skipped_existing": 0,
            "skipped_grounded": 0,
        }
    summary = maintain_rolling_flight_schedule(horizon_days=horizon_days)
    return {"enabled": True, **summary}
