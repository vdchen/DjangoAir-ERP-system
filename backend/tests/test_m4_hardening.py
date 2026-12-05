from datetime import timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
import redis
from django.db import IntegrityError
from django.db.models.deletion import ProtectedError
from django.test import override_settings
from django.utils import timezone

from apps.accounts.models import CustomerProfile, User
from apps.bookings.models import Booking, BookingStatus, Passenger, Ticket, TicketStatus
from apps.copilot.models import ProposalStatus, RebookingProposal
from apps.integrations.metrics import HTTP_REQUESTS_TOTAL
from apps.integrations.models import (
    IdempotencyRecord,
    IdempotencyStatus,
    OutboxEvent,
    OutboxStatus,
    WebhookDelivery,
    WebhookSubscription,
)
from apps.integrations.ssrf import (
    SSRFBlockedError,
    build_pinned_url,
    is_ip_blocked,
    validate_webhook_url,
)
from apps.integrations.tasks import (
    dispatch_webhook_event,
    prune_old_outbox_events,
    relay_outbox_event,
    retry_failed_outbox_events,
)
from config import gunicorn_conf
from scripts.check_migrations_safe import inspect_migration_source


@pytest.mark.django_db
def test_h1_webhook_ssrf_validation_redirect_block_and_body_redaction(auth_client, users):
    sup = auth_client(users["supervisor"])

    # IP range checks including IPv4-mapped IPv6 and CGNAT
    assert is_ip_blocked("169.254.169.254") is True
    assert is_ip_blocked("127.0.0.1") is True
    assert is_ip_blocked("10.0.0.5") is True
    assert is_ip_blocked("100.64.1.2") is True
    assert is_ip_blocked("::ffff:169.254.169.254") is True
    assert is_ip_blocked("93.184.216.34") is False

    # IMDS blocked even when WEBHOOK_ALLOW_PRIVATE_URLS=True
    with override_settings(WEBHOOK_ALLOW_PRIVATE_URLS=True):
        with pytest.raises(SSRFBlockedError):
            validate_webhook_url("http://169.254.169.254/latest/meta-data/")

    with override_settings(WEBHOOK_ALLOW_PRIVATE_URLS=False):
        # HTTP scheme, internal hosts, embedded credentials, and private DNS resolutions rejected
        for bad_url in (
            "http://hooks.example.com/events",
            "https://127.0.0.1/hook",
            "https://169.254.169.254/latest/meta-data/",
            "https://user:pass@hooks.example.com/events",
            "https://backend.local/api/v1/metrics/",
        ):
            with pytest.raises(SSRFBlockedError):
                validate_webhook_url(bad_url)

        # DNS rebinding / private A-record rejected at serializer AND delivery time
        fake_private_dns = [(2, 1, 6, "", ("10.0.0.12", 443))]
        with patch("apps.integrations.ssrf.socket.getaddrinfo", return_value=fake_private_dns):
            resp = sup.post(
                "/api/v1/integrations/webhooks/",
                {
                    "name": "Evil Rebind",
                    "target_url": "https://rebind.attacker.example/hook",
                    "secret": "top-secret-key-1234",
                    "events": ["*"],
                },
                format="json",
            )
            assert resp.status_code == 400

        # Public DNS resolves cleanly and pins URL + Host header
        fake_public_dns = [(2, 1, 6, "", ("93.184.216.34", 443))]
        with patch("apps.integrations.ssrf.socket.getaddrinfo", return_value=fake_public_dns):
            ips = validate_webhook_url("https://hooks.partner.example:8443/cb")
            assert ips == ["93.184.216.34"]
            pinned_url, host_hdr = build_pinned_url(
                "https://hooks.partner.example:8443/cb", ips[0]
            )
            assert pinned_url == "https://93.184.216.34:8443/cb"
            assert host_hdr == "hooks.partner.example:8443"

        # Explicit exact-match internal allowlist permits only that exact URL
        with override_settings(
            WEBHOOK_ALLOWED_INTERNAL_URLS=["http://webhook_mock:5002/mock-webhook/events"]
        ):
            assert validate_webhook_url("http://webhook_mock:5002/mock-webhook/events") == []
            with pytest.raises(SSRFBlockedError):
                validate_webhook_url("http://webhook_mock:5002/mock-webhook/other")

    # Delivery never persists upstream response body and blocks 302 redirects
    sub = WebhookSubscription.objects.create(
        name="Redirect Partner",
        target_url="http://partner.local/hook",
        secret="secret-1234567890",
        events=["*"],
        is_active=True,
    )
    redirect_resp = MagicMock(status_code=302, text="AWS_SECRET_ACCESS_KEY=should-never-store")
    with patch("apps.integrations.tasks.requests.post", return_value=redirect_resp) as mock_post:
        res = dispatch_webhook_event("booking.confirmed", {"event": "booking.confirmed"})
    assert res["failed"] == 1
    assert mock_post.call_args.kwargs["allow_redirects"] is False
    delivery = WebhookDelivery.objects.filter(subscription=sub).first()
    assert delivery is not None
    assert delivery.success is False
    assert "AWS_SECRET_ACCESS_KEY" not in delivery.response_body
    assert "redirect" in delivery.response_body.lower()


@pytest.mark.django_db
def test_h6_scoped_idempotency_isolates_users_and_handles_locks_and_errors(
    api_client, auth_client, users, flight_setup
):
    flight = flight_setup["flight"]
    eco = flight_setup["eco"]
    other_user = User.objects.create_user(
        email="other.idem@example.com", password="Password123!"
    )

    payload_a = {
        "flight_id": str(flight.id),
        "seat_type_id": str(eco.id),
        "contact_email": users["customer"].email,
        "passengers": [{"first_name": "Alice", "last_name": "One", "document_number": "A1"}],
    }
    payload_b = {
        "flight_id": str(flight.id),
        "seat_type_id": str(eco.id),
        "contact_email": other_user.email,
        "passengers": [{"first_name": "Bob", "last_name": "Two", "document_number": "B2"}],
    }

    # Same Idempotency-Key used by two distinct authenticated users MUST NOT leak/collide
    resp_a = auth_client(users["customer"]).post(
        "/api/v1/bookings/",
        payload_a,
        format="json",
        HTTP_IDEMPOTENCY_KEY="shared-client-key",
    )
    assert resp_a.status_code == 201
    assert resp_a["X-Idempotent-Replayed"] == "false"

    resp_b = auth_client(other_user).post(
        "/api/v1/bookings/",
        payload_b,
        format="json",
        HTTP_IDEMPOTENCY_KEY="shared-client-key",
    )
    assert resp_b.status_code == 201
    assert resp_b["X-Idempotent-Replayed"] == "false"
    assert resp_b.data["booking_reference"] != resp_a.data["booking_reference"]

    # Active IN_PROGRESS lock returns HTTP 409 Conflict
    from apps.integrations.idempotency import _hash_request

    req_hash = _hash_request("POST", "/api/v1/bookings/", payload_a)
    in_flight_rec = IdempotencyRecord.objects.create(
        actor_scope=f"user:{users['customer'].id}",
        key="in-flight-key",
        status=IdempotencyStatus.IN_PROGRESS,
        locked_until=timezone.now() + timedelta(seconds=60),
        request_method="POST",
        request_path="/api/v1/bookings/",
        request_hash=req_hash,
    )
    conflict = auth_client(users["customer"]).post(
        "/api/v1/bookings/",
        payload_a,
        format="json",
        HTTP_IDEMPOTENCY_KEY="in-flight-key",
    )
    assert conflict.status_code == 409

    # Stale expired IN_PROGRESS lock is cleanly taken over
    IdempotencyRecord.objects.filter(pk=in_flight_rec.pk).update(
        locked_until=timezone.now() - timedelta(seconds=5)
    )
    takeover = auth_client(users["customer"]).post(
        "/api/v1/bookings/",
        payload_a,
        format="json",
        HTTP_IDEMPOTENCY_KEY="in-flight-key",
    )
    assert takeover.status_code == 201
    in_flight_rec.refresh_from_db()
    assert in_flight_rec.status == IdempotencyStatus.COMPLETED

    # 401/403 responses are NEVER cached under Idempotency-Key
    unauth = api_client.post(
        "/api/v1/cabinet/balance/top-up/",
        {"amount": "50.00"},
        format="json",
        HTTP_IDEMPOTENCY_KEY="auth-fail-key",
    )
    assert unauth.status_code == 401
    assert not IdempotencyRecord.objects.filter(key="auth-fail-key").exists()


@pytest.mark.django_db
def test_outbox_orphan_recovery_partial_dedup_async_replay_and_pruning(auth_client, users):
    sub_ok = WebhookSubscription.objects.create(
        name="Healthy Partner",
        target_url="http://healthy.local/hook",
        secret="secret-healthy-1234",
        events=["*"],
        is_active=True,
    )
    sub_flaky = WebhookSubscription.objects.create(
        name="Flaky Partner",
        target_url="http://flaky.local/hook",
        secret="secret-flaky-1234",
        events=["*"],
        is_active=True,
    )

    # 1. Partial failure retry skips already-succeeded subscription via outbox_event_id
    ev = OutboxEvent.objects.create(
        event_type="booking.confirmed",
        payload={"event": "booking.confirmed", "ref": "BK-PARTIAL"},
        max_attempts=3,
    )
    calls: list[str] = []

    def _first_attempt(url, **_kwargs):
        calls.append(url)
        if "flaky" in url:
            return MagicMock(status_code=503, text="down")
        return MagicMock(status_code=200, text="ok")

    with patch("apps.integrations.tasks.requests.post", side_effect=_first_attempt):
        r1 = relay_outbox_event(str(ev.id))
    assert r1["status"] == OutboxStatus.PENDING
    assert len(calls) == 2

    calls.clear()
    with patch(
        "apps.integrations.tasks.requests.post",
        return_value=MagicMock(status_code=200, text="ok"),
    ) as second_post:
        r2 = relay_outbox_event(str(ev.id))
    assert r2["status"] == "published"
    # Only flaky partner was retried; healthy partner was skipped (zero duplicate!)
    assert second_post.call_count == 1
    assert second_post.call_args.args[0] == sub_flaky.target_url
    assert WebhookDelivery.objects.filter(outbox_event=ev, subscription=sub_ok, success=True).count() == 1

    # 2. Orphaned attempts=0 OutboxEvent older than 30s is recovered by retry_failed_outbox_events
    orphan = OutboxEvent.objects.create(
        event_type="flight.updated",
        payload={"event": "flight.updated"},
        status=OutboxStatus.PENDING,
        attempts=0,
    )
    OutboxEvent.objects.filter(pk=orphan.pk).update(created_at=timezone.now() - timedelta(seconds=90))

    with patch(
        "apps.integrations.tasks.requests.post",
        return_value=MagicMock(status_code=200, text="ok"),
    ):
        swept = retry_failed_outbox_events()
    assert swept["retried"] == 1
    assert swept["published"] == 1
    orphan.refresh_from_db()
    assert orphan.status == OutboxStatus.PUBLISHED

    # 3. OUTBOX_REQUIRE_REDIS_PUBSUB=True fails outbox attempt if Redis Pub/Sub errors
    ev_redis = OutboxEvent.objects.create(
        event_type="booking.confirmed",
        payload={"event": "booking.confirmed"},
        max_attempts=3,
    )
    with (
        override_settings(OUTBOX_REQUIRE_REDIS_PUBSUB=True),
        patch("apps.integrations.tasks._get_redis_client", side_effect=redis.ConnectionError("down")),
        patch("apps.integrations.tasks.requests.post", return_value=MagicMock(status_code=200, text="ok")),
    ):
        r_redis = relay_outbox_event(str(ev_redis.id))
    assert r_redis["status"] == OutboxStatus.PENDING
    ev_redis.refresh_from_db()
    assert "Redis Pub/Sub" in ev_redis.last_error

    # 4. Non-eager OutboxEventReplayView queues asynchronously (202) instead of blocking Gunicorn
    sup = auth_client(users["supervisor"])
    with (
        override_settings(CELERY_TASK_ALWAYS_EAGER=False),
        patch("apps.integrations.views.relay_outbox_event.delay"),
    ):
        replay = sup.post(f"/api/v1/integrations/outbox/{ev_redis.id}/replay/")
    assert replay.status_code == 202
    assert replay.data["relay_result"]["status"] == "queued"

    # 5. prune_old_outbox_events removes expired terminal rows and retains recent/pending rows
    old_ev = OutboxEvent.objects.create(
        event_type="old.event",
        payload={"event": "old.event"},
        status=OutboxStatus.PUBLISHED,
    )
    old_ts = timezone.now() - timedelta(days=45)
    OutboxEvent.objects.filter(pk=old_ev.pk).update(created_at=old_ts)
    old_del = WebhookDelivery.objects.create(
        subscription=sub_ok,
        outbox_event=old_ev,
        event_type="old.event",
        payload={},
        response_status=200,
        success=True,
    )
    WebhookDelivery.objects.filter(pk=old_del.pk).update(delivered_at=old_ts)

    pruned = prune_old_outbox_events()
    assert pruned["outbox_deleted"] >= 1
    assert pruned["deliveries_deleted"] >= 1
    assert not OutboxEvent.objects.filter(pk=old_ev.pk).exists()
    assert OutboxEvent.objects.filter(pk=ev_redis.id).exists()


@pytest.mark.django_db
def test_prometheus_multiprocess_cardinality_and_gunicorn_hook(api_client, tmp_path):
    # Random 404 paths collapse to /<unmatched> (bounded cardinality)
    before = HTTP_REQUESTS_TOTAL.labels(method="GET", endpoint="/<unmatched>", status="404")._value.get()
    assert api_client.get("/api/v1/nonexistent-scanner-probe-11111/").status_code == 404
    assert api_client.get("/api/v1/nonexistent-scanner-probe-22222/").status_code == 404
    after = HTTP_REQUESTS_TOTAL.labels(method="GET", endpoint="/<unmatched>", status="404")._value.get()
    assert after - before == 2

    # Metrics endpoint aggregates via MultiProcessCollector when PROMETHEUS_MULTIPROC_DIR is set
    with (
        patch.dict("os.environ", {"PROMETHEUS_MULTIPROC_DIR": str(tmp_path)}),
        patch("apps.integrations.metrics.multiprocess.MultiProcessCollector") as mock_collector,
        patch("apps.integrations.metrics.generate_latest", return_value=b"# HELP test\n"),
    ):
        resp = api_client.get("/api/v1/metrics/")
    assert resp.status_code == 200
    mock_collector.assert_called_once()

    # Gunicorn child_exit cleans up dead worker shard
    worker = MagicMock(pid=4242)
    with (
        patch.dict("os.environ", {"PROMETHEUS_MULTIPROC_DIR": str(tmp_path)}),
        patch("prometheus_client.multiprocess.mark_process_dead") as mock_dead,
    ):
        gunicorn_conf.child_exit(None, worker)
    mock_dead.assert_called_once_with(4242)


@pytest.mark.django_db
def test_hardened_migration_checker_and_db_constraints_and_protect(users, flight_setup):
    # Hardened AST checker catches implicit AlterField, blocking AddField index/FK, AddIndex, AddConstraint, RunSQL
    hazardous_src = """
from django.db import migrations, models

class Migration(migrations.Migration):
    dependencies = [("bookings", "0001_initial")]
    operations = [
        migrations.AddField(model_name="booking", name="code", field=models.CharField(default="", max_length=16, db_index=True)),
        migrations.AddField(model_name="booking", name="ref_user", field=models.ForeignKey(null=True, on_delete=models.PROTECT, to="accounts.user")),
        migrations.AlterField(model_name="booking", name="contact_email", field=models.EmailField(max_length=254)),
        migrations.AddIndex(model_name="booking", index=models.Index(fields=["status"], name="bad_idx")),
        migrations.AddConstraint(model_name="booking", constraint=models.CheckConstraint(condition=models.Q(total_amount__gte=0), name="bad_chk")),
        migrations.RunSQL("ALTER TABLE bookings_booking ADD COLUMN raw int;"),
    ]
"""
    hazards = inspect_migration_source(hazardous_src, "synthetic_hazards.py")
    ops = [h.operation for h in hazards]
    assert ops.count("AddField") == 2
    assert "AlterField" in ops
    assert "AddIndex" in ops
    assert "AddConstraint" in ops
    assert "RunSQL" in ops

    # PROTECT prevents cascading deletion of financial/audit records
    customer = users["customer"]
    CustomerProfile.objects.get_or_create(user=customer)
    with pytest.raises(ProtectedError):
        customer.delete()

    # Partial unique index enforces at most one active ticket per (flight, seat_number)
    flight = flight_setup["flight"]
    eco = flight_setup["eco"]
    booking = Booking.objects.create(
        user=customer,
        contact_email=customer.email,
        total_amount=Decimal("200.00"),
        status=BookingStatus.PAID,
    )
    pax = Passenger.objects.create(first_name="Seat", last_name="Guard", document_number="SG1")
    t1 = Ticket.objects.create(
        booking=booking,
        flight=flight,
        passenger=pax,
        seat_type=eco,
        seat_number="9A",
        base_fare=Decimal("200.00"),
        status=TicketStatus.PAID,
    )
    from django.db import transaction

    with pytest.raises(IntegrityError):
        with transaction.atomic():
            Ticket.objects.create(
                booking=booking,
                flight=flight,
                passenger=pax,
                seat_type=eco,
                seat_number="9A",
                base_fare=Decimal("200.00"),
                status=TicketStatus.RESERVED,
            )

    # Partial unique index enforces at most one CONFIRMED RebookingProposal per original_ticket
    RebookingProposal.objects.create(
        user=customer,
        original_ticket=t1,
        proposed_flight=flight,
        proposed_seat_type=eco,
        status=ProposalStatus.CONFIRMED,
    )
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            RebookingProposal.objects.create(
                user=customer,
                original_ticket=t1,
                proposed_flight=flight,
                proposed_seat_type=eco,
                status=ProposalStatus.CONFIRMED,
            )
