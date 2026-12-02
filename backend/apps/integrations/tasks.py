import json
import logging
import threading
import time
import uuid
from datetime import timedelta
from functools import partial

import redis
import requests
from celery import shared_task
from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .events import compute_webhook_signature, compute_webhook_signature_v2
from .metrics import OUTBOX_EVENTS_TOTAL
from .models import OutboxEvent, OutboxStatus, WebhookDelivery, WebhookSubscription
from .ssrf import SSRFBlockedError, post_pinned_webhook, validate_webhook_url

logger = logging.getLogger(__name__)

_REDIS_POOL_LOCK = threading.Lock()
_REDIS_POOLS: dict[str, redis.ConnectionPool] = {}


def _get_redis_client(url: str) -> redis.Redis:
    """Return a Redis client backed by a shared connection pool (avoids per-event TCP churn)."""
    with _REDIS_POOL_LOCK:
        pool = _REDIS_POOLS.get(url)
        if pool is None:
            pool = redis.ConnectionPool.from_url(
                url,
                max_connections=20,
                socket_connect_timeout=1,
                socket_timeout=1,
            )
            _REDIS_POOLS[url] = pool
    return redis.Redis(connection_pool=pool)


def _safe_delivery_summary(status_code: int, ok: bool) -> str:
    """Return a non-PII, SSRF-safe delivery diagnostic without leaking upstream response bodies."""
    if 300 <= status_code < 400:
        return f"Blocked HTTP redirect ({status_code})"
    return f"HTTP {status_code} ({'OK' if ok else 'ERROR'})"


@shared_task(name="integrations.dispatch_webhook_event")
def dispatch_webhook_event(
    event_type: str,
    envelope: dict,
    *,
    outbox_event_id: str | uuid.UUID | None = None,
) -> dict:
    subscriptions = list(WebhookSubscription.objects.filter(is_active=True))
    outbox_uuid = uuid.UUID(str(outbox_event_id)) if outbox_event_id else None
    already_delivered_ids: set = set()
    if outbox_uuid:
        already_delivered_ids = set(
            WebhookDelivery.objects.filter(
                outbox_event_id=outbox_uuid,
                success=True,
            ).values_list("subscription_id", flat=True)
        )

    body_bytes = json.dumps(envelope, default=str, separators=(",", ":")).encode("utf-8")
    timestamp_str = str(int(time.time()))
    allow_private = bool(getattr(settings, "WEBHOOK_ALLOW_PRIVATE_URLS", False))
    delivered = 0
    failed = 0
    skipped = 0

    for sub in subscriptions:
        if not sub.matches_event(event_type):
            continue
        if sub.id in already_delivered_ids:
            skipped += 1
            continue

        try:
            resolved_ips = validate_webhook_url(sub.target_url, resolve_dns=not allow_private)
        except SSRFBlockedError as exc:
            logger.warning("Blocked outbound webhook delivery for %s: %s", sub.id, exc)
            WebhookDelivery.objects.create(
                subscription=sub,
                outbox_event_id=outbox_event_id,
                event_type=event_type,
                payload=envelope,
                response_status=None,
                response_body=f"Blocked by SSRF policy: {exc}"[:255],
                success=False,
            )
            failed += 1
            continue

        signature = compute_webhook_signature(sub.secret, body_bytes)
        signature_v2 = compute_webhook_signature_v2(sub.secret, timestamp_str, body_bytes)
        headers = {
            "Content-Type": "application/json",
            "X-DjangoAir-Event": event_type,
            "X-DjangoAir-Timestamp": timestamp_str,
            "X-DjangoAir-Signature": signature,
            "X-DjangoAir-Signature-V2": signature_v2,
        }
        try:
            if not allow_private and resolved_ips:
                resp = post_pinned_webhook(
                    sub.target_url,
                    pinned_ip=resolved_ips[0],
                    data=body_bytes,
                    headers=headers,
                    timeout=settings.WEBHOOK_TIMEOUT_SECONDS,
                )
            else:
                resp = requests.post(
                    sub.target_url,
                    data=body_bytes,
                    headers=headers,
                    timeout=settings.WEBHOOK_TIMEOUT_SECONDS,
                    allow_redirects=False,
                )
            ok = 200 <= resp.status_code < 300
            WebhookDelivery.objects.create(
                subscription=sub,
                outbox_event_id=outbox_event_id,
                event_type=event_type,
                payload=envelope,
                response_status=resp.status_code,
                response_body=_safe_delivery_summary(resp.status_code, ok),
                success=ok,
            )
            if ok:
                delivered += 1
            else:
                failed += 1
        except (requests.RequestException, OSError) as exc:
            logger.warning("Webhook delivery failed for %s: %s", sub.id, type(exc).__name__)
            WebhookDelivery.objects.create(
                subscription=sub,
                outbox_event_id=outbox_event_id,
                event_type=event_type,
                payload=envelope,
                response_status=None,
                response_body=f"Delivery error: {type(exc).__name__}",
                success=False,
            )
            failed += 1

    return {"event": event_type, "delivered": delivered, "failed": failed, "skipped": skipped}


@shared_task(name="integrations.relay_outbox_event")
def relay_outbox_event(outbox_id: str) -> dict:
    """Relay a committed OutboxEvent to Redis Pub/Sub and outbound webhooks with DLQ tracking.

    Uses a lock-free network I/O pattern: short row-locked claim (with skip_locked),
    network delivery outside any DB transaction, then short row-locked finalization.
    """
    lease_seconds = int(getattr(settings, "OUTBOX_LEASE_SECONDS", 120))
    now = timezone.now()
    with transaction.atomic():
        outbox = (
            OutboxEvent.objects.select_for_update(of=("self",), skip_locked=True)
            .filter(pk=outbox_id)
            .first()
        )
        if not outbox or outbox.status == OutboxStatus.PUBLISHED:
            return {"status": "skipped", "outbox_id": outbox_id}
        if (
            outbox.status == OutboxStatus.PROCESSING
            and outbox.next_retry_at is not None
            and outbox.next_retry_at > now
        ):
            return {"status": "skipped", "outbox_id": outbox_id, "reason": "in_flight"}

        outbox.status = OutboxStatus.PROCESSING
        outbox.attempts += 1
        outbox.next_retry_at = now + timedelta(seconds=lease_seconds)
        outbox.save(update_fields=["status", "attempts", "next_retry_at"])
        event_type = outbox.event_type
        payload = outbox.payload
        attempts = outbox.attempts
        max_attempts = outbox.max_attempts

    errors: list[str] = []

    # 1. Publish to Redis Pub/Sub for Flask Mobile WebSocket subscribers via pooled client
    require_redis = bool(getattr(settings, "OUTBOX_REQUIRE_REDIS_PUBSUB", False))
    try:
        client = _get_redis_client(settings.REDIS_URL)
        client.publish(settings.REDIS_EVENTS_CHANNEL, json.dumps(payload, default=str))
    except (redis.RedisError, OSError) as exc:
        if require_redis:
            logger.error("Redis publish failed for outbox %s: %s", outbox_id, exc)
            errors.append(f"Redis Pub/Sub error: {type(exc).__name__}")
        else:
            logger.debug("Redis publish unavailable for outbox %s: %s", outbox_id, exc)

    # 2. Deliver to active webhook subscriptions (skipping already-succeeded ones on retry)
    wh_result = dispatch_webhook_event(event_type, payload, outbox_event_id=str(outbox_id))
    if wh_result["failed"] > 0:
        errors.append(f"{wh_result['failed']} webhook delivery failure(s)")

    with transaction.atomic():
        outbox = OutboxEvent.objects.select_for_update(of=("self",)).filter(pk=outbox_id).first()
        if not outbox:
            return {"status": "skipped", "outbox_id": outbox_id}

        if not errors:
            outbox.status = OutboxStatus.PUBLISHED
            outbox.published_at = timezone.now()
            outbox.last_error = ""
            outbox.next_retry_at = None
            outbox.save(update_fields=["status", "published_at", "last_error", "next_retry_at"])
            OUTBOX_EVENTS_TOTAL.labels(
                event_type=outbox.event_type, status=OutboxStatus.PUBLISHED
            ).inc()
            return {"status": "published", "outbox_id": str(outbox.id), "webhooks": wh_result}

        outbox.last_error = "; ".join(errors)
        if attempts >= max_attempts:
            outbox.status = OutboxStatus.DEAD_LETTER
            outbox.next_retry_at = None
            OUTBOX_EVENTS_TOTAL.labels(
                event_type=outbox.event_type, status=OutboxStatus.DEAD_LETTER
            ).inc()
        else:
            outbox.status = OutboxStatus.PENDING
            backoff_seconds = min(30 * (2 ** max(attempts - 1, 0)), 3600)
            outbox.next_retry_at = timezone.now() + timedelta(seconds=backoff_seconds)
        outbox.save(update_fields=["status", "last_error", "next_retry_at"])
        return {"status": outbox.status, "outbox_id": str(outbox.id), "error": outbox.last_error}


@shared_task(name="integrations.retry_failed_outbox_events")
def retry_failed_outbox_events(batch_size: int = 50) -> dict:
    """Celery Beat sweeper retrying due rows, recovering orphaned attempts=0 rows, and expired PROCESSING leases."""
    now = timezone.now()
    orphan_age = int(getattr(settings, "OUTBOX_ORPHAN_AGE_SECONDS", 30))
    lease_seconds = int(getattr(settings, "OUTBOX_LEASE_SECONDS", 120))
    orphan_cutoff = now - timedelta(seconds=orphan_age)

    due_filter = (
        Q(
            status=OutboxStatus.PENDING,
            attempts__gt=0,
            next_retry_at__isnull=False,
            next_retry_at__lte=now,
        )
        | Q(
            status=OutboxStatus.PENDING,
            attempts=0,
            created_at__lte=orphan_cutoff,
            next_retry_at__isnull=True,
        )
        | Q(
            status=OutboxStatus.PENDING,
            attempts=0,
            created_at__lte=orphan_cutoff,
            next_retry_at__lte=now,
        )
        | Q(
            status=OutboxStatus.PROCESSING,
            next_retry_at__isnull=False,
            next_retry_at__lte=now,
        )
    )

    with transaction.atomic():
        claimed_rows = list(
            OutboxEvent.objects.select_for_update(of=("self",), skip_locked=True)
            .filter(due_filter)
            .order_by("created_at")[:batch_size]
        )
        claimed_ids = [str(ev.id) for ev in claimed_rows]
        if claimed_ids:
            OutboxEvent.objects.filter(pk__in=claimed_ids).update(
                status=OutboxStatus.PENDING,
                next_retry_at=now + timedelta(seconds=lease_seconds),
            )
        if not getattr(settings, "CELERY_TASK_ALWAYS_EAGER", False):
            for ev_id in claimed_ids:
                transaction.on_commit(partial(relay_outbox_event.delay, ev_id))

    if not getattr(settings, "CELERY_TASK_ALWAYS_EAGER", False):
        return {
            "retried": len(claimed_ids),
            "queued": len(claimed_ids),
            "published": 0,
            "dead_lettered": 0,
        }

    retried = 0
    published = 0
    dead_lettered = 0
    for ev_id in claimed_ids:
        res = relay_outbox_event(ev_id)
        retried += 1
        if res.get("status") == "published":
            published += 1
        elif res.get("status") == OutboxStatus.DEAD_LETTER:
            dead_lettered += 1
    return {"retried": retried, "published": published, "dead_lettered": dead_lettered}


@shared_task(name="integrations.prune_old_outbox_events")
def prune_old_outbox_events() -> dict:
    """Celery Beat daily retention task pruning old terminal OutboxEvent & WebhookDelivery rows."""
    retention_days = int(getattr(settings, "OUTBOX_RETENTION_DAYS", 30))
    cutoff = timezone.now() - timedelta(days=retention_days)
    deliveries_deleted, _ = WebhookDelivery.objects.filter(delivered_at__lt=cutoff).delete()
    outbox_deleted, _ = OutboxEvent.objects.filter(
        status__in=[OutboxStatus.PUBLISHED, OutboxStatus.DEAD_LETTER],
        created_at__lt=cutoff,
    ).delete()
    return {
        "outbox_deleted": outbox_deleted,
        "deliveries_deleted": deliveries_deleted,
        "retention_days": retention_days,
    }
