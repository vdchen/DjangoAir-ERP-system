from django.conf import settings
from django.db import transaction
from django.shortcuts import get_object_or_404
from rest_framework import generics, status
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.permissions import IsSupervisor

from .models import OutboxEvent, OutboxStatus, WebhookDelivery, WebhookSubscription
from .pagination import OptionalPageNumberPagination
from .serializers import (
    OutboxEventSerializer,
    WebhookDeliverySerializer,
    WebhookSubscriptionSerializer,
)
from .tasks import relay_outbox_event


class _BoundedListMixin:
    """Cap unpaginated legacy list responses while allowing full ?page= pagination."""

    unpaginated_limit = 100

    def list(self, request, *args, **kwargs):
        queryset = self.filter_queryset(self.get_queryset())
        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        serializer = self.get_serializer(queryset[: self.unpaginated_limit], many=True)
        return Response(serializer.data)


class WebhookSubscriptionListCreateView(_BoundedListMixin, generics.ListCreateAPIView):
    queryset = WebhookSubscription.objects.all()
    serializer_class = WebhookSubscriptionSerializer
    permission_classes = [IsSupervisor]
    pagination_class = OptionalPageNumberPagination


class WebhookSubscriptionDetailView(generics.RetrieveUpdateDestroyAPIView):
    queryset = WebhookSubscription.objects.all()
    serializer_class = WebhookSubscriptionSerializer
    permission_classes = [IsSupervisor]


class WebhookDeliveryListView(_BoundedListMixin, generics.ListAPIView):
    queryset = WebhookDelivery.objects.select_related("subscription").all()
    serializer_class = WebhookDeliverySerializer
    permission_classes = [IsSupervisor]
    pagination_class = OptionalPageNumberPagination
    unpaginated_limit = 50


class OutboxEventListView(_BoundedListMixin, generics.ListAPIView):
    serializer_class = OutboxEventSerializer
    permission_classes = [IsSupervisor]
    pagination_class = OptionalPageNumberPagination
    unpaginated_limit = 50

    def get_queryset(self):
        qs = OutboxEvent.objects.all()
        status_filter = self.request.query_params.get("status", "").strip().upper()
        if status_filter:
            qs = qs.filter(status=status_filter)
        return qs


class OutboxEventReplayView(APIView):
    """Supervisor action to reset and asynchronously replay a PENDING or DEAD_LETTER outbox event."""

    permission_classes = [IsSupervisor]

    def post(self, _request, pk):
        with transaction.atomic():
            outbox = get_object_or_404(
                OutboxEvent.objects.select_for_update(of=("self",)), pk=pk
            )
            outbox.status = OutboxStatus.PENDING
            outbox.attempts = 0
            outbox.last_error = ""
            outbox.next_retry_at = None
            outbox.save(update_fields=["status", "attempts", "last_error", "next_retry_at"])

            if not getattr(settings, "CELERY_TASK_ALWAYS_EAGER", False):
                outbox_id = str(outbox.id)
                transaction.on_commit(lambda: relay_outbox_event.delay(outbox_id))

        if getattr(settings, "CELERY_TASK_ALWAYS_EAGER", False):
            result = relay_outbox_event.apply(args=[str(outbox.id)]).get()
            outbox.refresh_from_db()
            return Response(
                {"outbox": OutboxEventSerializer(outbox).data, "relay_result": result},
                status=status.HTTP_200_OK,
            )

        return Response(
            {
                "outbox": OutboxEventSerializer(outbox).data,
                "relay_result": {"status": "queued", "outbox_id": str(outbox.id)},
            },
            status=status.HTTP_202_ACCEPTED,
        )
