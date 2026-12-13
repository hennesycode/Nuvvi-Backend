from django.db.models import Q
from django.utils.dateparse import parse_datetime
from drf_spectacular.utils import OpenApiParameter, OpenApiTypes, extend_schema
from rest_framework import status as http_status
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import AuditLog
from .serializers import AuditLogSerializer, PortalAuditLogSerializer
from apps.core.openapi import paginated_response


class IsAdministrativeUser(BasePermission):
    def has_permission(self, request, view):
        user = request.user
        return bool(user and user.is_authenticated and user.is_staff)


class AuditLogPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = "page_size"
    max_page_size = 100


class AuditLogListView(APIView):
    permission_classes = [IsAdministrativeUser]

    @extend_schema(
        parameters=[
            OpenApiParameter("search", str), OpenApiParameter("status", str),
            OpenApiParameter("action", str), OpenApiParameter("start_date", OpenApiTypes.DATETIME),
            OpenApiParameter("end_date", OpenApiTypes.DATETIME),
            OpenApiParameter("page", int), OpenApiParameter("page_size", int),
        ],
        responses={200: paginated_response("AuditLogPage", AuditLogSerializer)},
    )
    def get(self, request):
        queryset = AuditLog.objects.select_related("actor").all()

        search = (request.query_params.get("search") or "").strip()
        status = (request.query_params.get("status") or "").strip()
        action = (request.query_params.get("action") or "").strip()
        start_date = self._parse_date(request.query_params.get("start_date"))
        end_date = self._parse_date(request.query_params.get("end_date"))

        if search:
            queryset = queryset.filter(
                Q(actor__full_name__icontains=search)
                | Q(actor__email__icontains=search)
                | Q(actor__username__icontains=search)
                | Q(actor__identification_number__icontains=search)
                | Q(action__icontains=search)
                | Q(entity__icontains=search)
                | Q(message__icontains=search)
                | Q(error_message__icontains=search)
                | Q(request_path__icontains=search)
            )

        if status:
            queryset = queryset.filter(status=status)
        if action:
            queryset = queryset.filter(action=action)
        if start_date:
            queryset = queryset.filter(created_at__gte=start_date)
        if end_date:
            queryset = queryset.filter(created_at__lte=end_date)

        paginator = AuditLogPagination()
        page = paginator.paginate_queryset(queryset, request)
        serializer = AuditLogSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)

    def _parse_date(self, value):
        if not value:
            return None
        parsed = parse_datetime(value)
        if parsed is None:
            return None
        return parsed


class PortalActivityListView(APIView):
    """Tenant-scoped activity feed for company portal users."""

    permission_classes = [IsAuthenticated]

    @extend_schema(
        parameters=[
            OpenApiParameter("company_id", OpenApiTypes.UUID),
            OpenApiParameter("search", str), OpenApiParameter("status", str),
            OpenApiParameter("action", str), OpenApiParameter("page", int),
            OpenApiParameter("page_size", int),
        ],
        responses={200: paginated_response("PortalAuditLogPage", PortalAuditLogSerializer)},
    )
    def get(self, request):
        from apps.companies.models import Company
        from apps.tenants.models import TenantUser

        user = request.user
        authorized_companies = (
            Company.objects.filter(archived_at__isnull=True, tenant__isnull=False)
            .filter(
                Q(owner_user=user)
                | Q(tenant__users__user=user, tenant__users__is_active=True)
            )
            .distinct()
        )
        authorized_tenant_ids = set(
            authorized_companies.values_list("tenant_id", flat=True)
        )
        authorized_tenant_ids.update(
            TenantUser.objects.filter(user=user, is_active=True).values_list("tenant_id", flat=True)
        )

        company_id = (request.query_params.get("company_id") or "").strip()
        if company_id:
            target_company = authorized_companies.filter(pk=company_id).first()
            if not target_company:
                return Response(
                    {"detail": "No tienes autorización para consultar la actividad de esta empresa."},
                    status=http_status.HTTP_403_FORBIDDEN,
                )
            scoped_tenant_ids = {target_company.tenant_id}
        else:
            scoped_tenant_ids = authorized_tenant_ids

        if not scoped_tenant_ids:
            return Response({"count": 0, "next": None, "previous": None, "results": []})

        queryset = AuditLog.objects.select_related("actor").filter(tenant_id__in=scoped_tenant_ids)

        search = (request.query_params.get("search") or "").strip()
        status_filter = (request.query_params.get("status") or "").strip()
        action = (request.query_params.get("action") or "").strip()

        if search:
            queryset = queryset.filter(
                Q(actor__full_name__icontains=search)
                | Q(actor__email__icontains=search)
                | Q(action__icontains=search)
                | Q(message__icontains=search)
            )
        if status_filter:
            queryset = queryset.filter(status=status_filter)
        if action:
            queryset = queryset.filter(action=action)

        paginator = AuditLogPagination()
        page = paginator.paginate_queryset(queryset, request)
        serializer = PortalAuditLogSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)
