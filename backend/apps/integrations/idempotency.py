import hashlib
import json
from datetime import timedelta
from functools import wraps

from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework import status
from rest_framework.response import Response

from .models import IdempotencyRecord, IdempotencyStatus

_IDEMPOTENCY_LOCK_SECONDS = 60
_NON_CACHEABLE_STATUSES = frozenset({401, 402, 403, 409, 429})


def _hash_request(method: str, path: str, data) -> str:
    canonical = json.dumps(
        {"method": method, "path": path, "data": data},
        sort_keys=True,
        default=str,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _extract_actor_scope(request) -> str:
    """Scope Idempotency-Key per authenticated user ID or client IP (prevents H-6 cross-user replay)."""
    user = getattr(request, "user", None)
    if user is not None and getattr(user, "is_authenticated", False):
        return f"user:{user.id}"

    remote_addr = (request.META.get("REMOTE_ADDR") or "").strip()
    xff = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if xff:
        # Use rightmost entry appended by trusted reverse proxy (Nginx)
        ip = xff.split(",")[-1].strip() or remote_addr
    else:
        ip = remote_addr
    return f"anon:{ip or 'unknown'}"[:80]


def idempotent_endpoint(view_method):
    """Decorator providing atomic lock-first, actor-scoped Idempotency-Key deduplication.

    - Runs inside the DRF view method (strictly AFTER authentication & permission checks).
    - Atomically inserts an `IN_PROGRESS` lock row on `(actor_scope, key)` before executing
      `view_method`, preventing concurrent double-booking / double-charge TOCTOU races.
    - Replays deterministic `COMPLETED` responses with `X-Idempotent-Replayed: true`.
    - Returns HTTP 409 on payload hash mismatch or concurrent in-flight collision.
    - Deletes the lock row (never caches) on 401/402/403/409/429, 5xx, or unhandled exceptions.
    """

    @wraps(view_method)
    def wrapper(self, request, *args, **kwargs):
        raw_key = request.headers.get("Idempotency-Key", "").strip()
        if not raw_key:
            return view_method(self, request, *args, **kwargs)

        if len(raw_key) > 128:
            return Response(
                {"detail": "Idempotency-Key header must be 128 characters or fewer."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        actor_scope = _extract_actor_scope(request)
        req_hash = _hash_request(request.method, request.path, request.data)
        now = timezone.now()
        lock_expiry = now + timedelta(seconds=_IDEMPOTENCY_LOCK_SECONDS)

        record = None
        try:
            with transaction.atomic():
                record = IdempotencyRecord.objects.create(
                    actor_scope=actor_scope,
                    key=raw_key,
                    status=IdempotencyStatus.IN_PROGRESS,
                    locked_until=lock_expiry,
                    request_method=request.method,
                    request_path=request.path,
                    request_hash=req_hash,
                    response_status=0,
                    response_body={},
                )
        except IntegrityError:
            existing = IdempotencyRecord.objects.filter(
                actor_scope=actor_scope, key=raw_key
            ).first()
            if existing is None:
                # Rare race where a conflicting row was just deleted; fail fast so client retries safely
                resp = Response(
                    {"detail": "Concurrent request in progress for this Idempotency-Key; please retry."},
                    status=status.HTTP_409_CONFLICT,
                )
                resp["Retry-After"] = "1"
                return resp
            if existing.request_hash != req_hash:
                return Response(
                    {"detail": "Idempotency-Key was already used with a different request payload."},
                    status=status.HTTP_409_CONFLICT,
                )
            if existing.status == IdempotencyStatus.COMPLETED:
                resp = Response(existing.response_body, status=existing.response_status)
                resp["X-Idempotent-Replayed"] = "true"
                return resp

            # Existing IN_PROGRESS lock: take over only if stale (worker crashed before finalizing)
            if existing.locked_until and existing.locked_until <= now:
                taken = IdempotencyRecord.objects.filter(
                    pk=existing.pk,
                    status=IdempotencyStatus.IN_PROGRESS,
                    locked_until__lte=now,
                ).update(locked_until=lock_expiry)
                if taken == 1:
                    existing.locked_until = lock_expiry
                    record = existing
                else:
                    resp = Response(
                        {"detail": "Request with this Idempotency-Key is currently in progress."},
                        status=status.HTTP_409_CONFLICT,
                    )
                    resp["Retry-After"] = "1"
                    return resp
            else:
                resp = Response(
                    {"detail": "Request with this Idempotency-Key is currently in progress."},
                    status=status.HTTP_409_CONFLICT,
                )
                resp["Retry-After"] = "1"
                return resp

        try:
            response = view_method(self, request, *args, **kwargs)
        except Exception:
            IdempotencyRecord.objects.filter(
                pk=record.pk, status=IdempotencyStatus.IN_PROGRESS
            ).delete()
            raise

        status_code = getattr(response, "status_code", 500)
        if (
            status_code < 200
            or status_code >= 500
            or status_code in _NON_CACHEABLE_STATUSES
        ):
            IdempotencyRecord.objects.filter(
                pk=record.pk, status=IdempotencyStatus.IN_PROGRESS
            ).delete()
            return response

        serialized = json.loads(json.dumps(response.data, default=str))
        IdempotencyRecord.objects.filter(pk=record.pk).update(
            status=IdempotencyStatus.COMPLETED,
            locked_until=None,
            response_status=status_code,
            response_body=serialized,
        )
        response["X-Idempotent-Replayed"] = "false"
        return response

    return wrapper
