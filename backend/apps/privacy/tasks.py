from celery import shared_task
from django.conf import settings

from .services import purge_expired_pii


@shared_task(name="privacy.purge_expired_gdpr_data")
def purge_expired_gdpr_data() -> dict:
    """Celery Beat daily retention task scrubbing stale EmailLog previews and expired IdempotencyRecords."""
    email_days = int(getattr(settings, "GDPR_EMAIL_RETENTION_DAYS", 365))
    idem_days = int(getattr(settings, "GDPR_IDEMPOTENCY_RETENTION_DAYS", 30))
    return purge_expired_pii(
        email_retention_days=email_days,
        idempotency_retention_days=idem_days,
    )
