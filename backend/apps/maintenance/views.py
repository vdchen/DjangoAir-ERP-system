from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.permissions import IsCheckInManagerOrAbove, IsSupervisor
from apps.fleet.serializers import AirplaneSerializer
from apps.integrations.pagination import OptionalPageNumberPagination

from .models import MaintenanceLog
from .serializers import (
    AirplaneStatusUpdateSerializer,
    MaintenanceLogCreateSerializer,
    MaintenanceLogSerializer,
)
from .services import (
    MaintenanceActionError,
    complete_maintenance_log,
    create_maintenance_log,
    set_airplane_operational_status,
)


class StaffMaintenanceLogListCreateView(APIView):
    def get_permissions(self):
        if self.request.method == "GET":
            return [IsCheckInManagerOrAbove()]
        return [IsSupervisor()]

    def get(self, request):
        qs = MaintenanceLog.objects.select_related("airplane", "logged_by").all()
        airplane_id = request.query_params.get("airplane_id")
        if airplane_id:
            qs = qs.filter(airplane_id=airplane_id)
        paginator = OptionalPageNumberPagination()
        page = paginator.paginate_queryset(qs, request, view=self)
        if page is not None:
            return paginator.get_paginated_response(MaintenanceLogSerializer(page, many=True).data)
        return Response(MaintenanceLogSerializer(qs, many=True).data)

    def post(self, request):
        serializer = MaintenanceLogCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        log = create_maintenance_log(
            airplane_id=data["airplane_id"],
            check_type=data["check_type"],
            severity=data["severity"],
            log_status=data["status"],
            description=data["description"],
            actor=request.user,
        )
        log = MaintenanceLog.objects.select_related("airplane", "logged_by").get(pk=log.pk)
        return Response(MaintenanceLogSerializer(log).data, status=status.HTTP_201_CREATED)


class StaffMaintenanceCompleteView(APIView):
    permission_classes = [IsSupervisor]

    def post(self, request, pk):
        try:
            log = complete_maintenance_log(log_id=pk)
        except MaintenanceActionError as exc:
            return Response({"detail": exc.detail}, status=exc.status_code)
        log = MaintenanceLog.objects.select_related("airplane", "logged_by").get(pk=log.pk)
        return Response(MaintenanceLogSerializer(log).data, status=status.HTTP_200_OK)


class StaffAirplaneStatusUpdateView(APIView):
    permission_classes = [IsSupervisor]

    def patch(self, request, pk):
        serializer = AirplaneStatusUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        airplane = set_airplane_operational_status(
            airplane_id=pk,
            operational_status=serializer.validated_data["operational_status"],
        )
        return Response(AirplaneSerializer(airplane).data, status=status.HTTP_200_OK)
