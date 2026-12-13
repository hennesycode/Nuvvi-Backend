from django.db.models import Q
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.audit.models import AuditLog
from apps.audit.services import write_audit_log
from apps.companies.models import Company
from apps.companies.serializers import fetch_catalogs
from apps.tenants.models import TenantUser
from .models import CommercialContact
from .serializers import CommercialContactSerializer

WRITE_ALLOWED_ROLES = {
    TenantUser.Role.OWNER,
    TenantUser.Role.ADMIN,
    TenantUser.Role.ACCOUNTANT,
    TenantUser.Role.SELLER,
}


class ContactPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = "page_size"
    max_page_size = 100


def _resolve_authorized_company_and_tenant(request, *, require_write=False):
    user = request.user
    authorized_companies = (
        Company.objects.select_related("tenant")
        .filter(archived_at__isnull=True, tenant__isnull=False)
        .filter(
            Q(owner_user=user)
            | Q(tenant__users__user=user, tenant__users__is_active=True)
        )
        .distinct()
        .order_by("legal_name")
    )

    company_id = (
        request.query_params.get("company_id")
        or (request.data.get("company_id") if isinstance(request.data, dict) else None)
        or request.META.get("HTTP_X_COMPANY_ID")
        or ""
    ).strip()

    if company_id:
        company = authorized_companies.filter(pk=company_id).first()
        if not company:
            raise PermissionDenied("No tienes autorización para operar sobre esta empresa.")
    else:
        company = authorized_companies.first()
        if not company:
            raise PermissionDenied("No tienes una empresa activa asociada.")

    if require_write:
        is_owner = company.owner_user_id == user.id
        if not is_owner:
            membership = TenantUser.objects.filter(tenant=company.tenant, user=user, is_active=True).first()
            if not membership or membership.role not in WRITE_ALLOWED_ROLES:
                raise PermissionDenied("Tu rol empresarial es de solo lectura para gestionar clientes comerciales.")

    return company, company.tenant


class CommercialContactViewSet(viewsets.ModelViewSet):
    serializer_class = CommercialContactSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = ContactPagination
    http_method_names = ["get", "post", "patch", "head", "options"]

    def get_queryset(self):
        user = self.request.user
        authorized_companies = (
            Company.objects.filter(archived_at__isnull=True, tenant__isnull=False)
            .filter(
                Q(owner_user=user)
                | Q(tenant__users__user=user, tenant__users__is_active=True)
            )
            .distinct()
        )
        company_id = (self.request.query_params.get("company_id") or self.request.META.get("HTTP_X_COMPANY_ID") or "").strip()
        if company_id:
            company = authorized_companies.filter(pk=company_id).first()
            if not company:
                raise PermissionDenied("No tienes autorización para consultar clientes de esta empresa.")
            qs = CommercialContact.objects.filter(tenant_id=company.tenant_id)
        else:
            tenant_ids = set(authorized_companies.values_list("tenant_id", flat=True))
            if not tenant_ids:
                return CommercialContact.objects.none()
            qs = CommercialContact.objects.filter(tenant_id__in=tenant_ids)

        search = (self.request.query_params.get("search") or "").strip()
        is_active = (self.request.query_params.get("is_active") or "").strip().lower()
        contact_type = (self.request.query_params.get("contact_type") or "").strip()

        if search:
            qs = qs.filter(
                Q(company_name__icontains=search)
                | Q(dni__icontains=search)
                | Q(email__icontains=search)
            )
        if is_active in ("true", "1"):
            qs = qs.filter(is_active=True)
        elif is_active in ("false", "0"):
            qs = qs.filter(is_active=False)
        if contact_type in (CommercialContact.TYPE_CUSTOMER, CommercialContact.TYPE_SUPPLIER, CommercialContact.TYPE_BOTH):
            qs = qs.filter(contact_type=contact_type)
        return qs

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        if self.request.method in ("POST", "PATCH", "PUT"):
            company, tenant = _resolve_authorized_company_and_tenant(self.request, require_write=True)
            ctx["tenant"] = tenant
            ctx["environment"] = company.environment
        return ctx

    def perform_create(self, serializer):
        company, tenant = _resolve_authorized_company_and_tenant(self.request, require_write=True)
        contact = serializer.save(tenant=tenant, created_by=self.request.user)
        write_audit_log(
            request=self.request,
            tenant=tenant,
            action="cliente_comercial_creado",
            entity="contacts.CommercialContact",
            status=AuditLog.STATUS_SUCCESS,
            message=f"Cliente comercial creado: {contact.company_name} ({contact.dni}).",
            metadata={"contact_id": str(contact.id), "dni": contact.dni},
        )

    def perform_update(self, serializer):
        company, tenant = _resolve_authorized_company_and_tenant(self.request, require_write=True)
        if serializer.instance.tenant_id != tenant.id:
            raise PermissionDenied("No puedes modificar clientes de otra empresa.")
        contact = serializer.save()
        write_audit_log(
            request=self.request,
            tenant=tenant,
            action="cliente_comercial_actualizado",
            entity="contacts.CommercialContact",
            status=AuditLog.STATUS_SUCCESS,
            message=f"Cliente comercial actualizado: {contact.company_name} ({contact.dni}).",
            metadata={"contact_id": str(contact.id), "dni": contact.dni},
        )

    @action(detail=True, methods=["post"], url_path="toggle-active")
    def toggle_active(self, request, pk=None):
        company, tenant = _resolve_authorized_company_and_tenant(request, require_write=True)
        contact = self.get_object()
        if contact.tenant_id != tenant.id:
            raise PermissionDenied("No puedes modificar clientes de otra empresa.")
        contact.is_active = not contact.is_active
        contact.save(update_fields=["is_active", "updated_at"])
        state_label = "activado" if contact.is_active else "desactivado"
        write_audit_log(
            request=request,
            tenant=tenant,
            action="cliente_comercial_estado_actualizado",
            entity="contacts.CommercialContact",
            status=AuditLog.STATUS_SUCCESS,
            message=f"Cliente comercial {state_label}: {contact.company_name} ({contact.dni}).",
            metadata={"contact_id": str(contact.id), "is_active": contact.is_active},
        )
        return Response(self.get_serializer(contact).data)


class PortalCatalogsView(APIView):
    """Read-only MATIAS catalogs for authenticated company portal users."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        company, _tenant = _resolve_authorized_company_and_tenant(request, require_write=False)
        return Response(fetch_catalogs(company.environment))
