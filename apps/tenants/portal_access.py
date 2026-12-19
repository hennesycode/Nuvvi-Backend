"""Resolución centralizada de la empresa activa y del rol del usuario en el portal empresarial.

Todos los módulos del portal (clientes comerciales, inventario, ...) deben reutilizar estas
funciones para garantizar el mismo aislamiento por tenant y el mismo modelo de permisos.
"""
import uuid

from django.db.models import Q
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.companies.models import Company
from .models import TenantUser

# Roles empresariales que pueden administrar la configuración y operaciones de inventario.
INVENTORY_MANAGE_ROLES = {
    TenantUser.Role.OWNER,
    TenantUser.Role.ADMIN,
    TenantUser.Role.WAREHOUSE,
}


def authorized_companies(user):
    """Empresas activas a las que el usuario tiene acceso (titular o membresía activa)."""
    return (
        Company.objects.select_related("tenant")
        .filter(archived_at__isnull=True, tenant__isnull=False)
        .filter(
            Q(owner_user=user)
            | Q(tenant__users__user=user, tenant__users__is_active=True)
        )
        .distinct()
        .order_by("legal_name")
    )


def _requested_company_id(request):
    value = request.query_params.get("company_id")
    if not value and hasattr(request.data, "get"):
        value = request.data.get("company_id")
    if not value:
        value = request.META.get("HTTP_X_COMPANY_ID")
    return str(value or "").strip()


def resolve_portal_company(
    request,
    *,
    allowed_roles=None,
    denied_message="Tu rol empresarial no tiene permiso para realizar esta acción.",
    require_explicit=False,
):
    """Devuelve ``(company, tenant, role)`` de la empresa autorizada para el usuario.

    - ``allowed_roles``: si se indica, el rol del usuario debe pertenecer al conjunto.
    - ``require_explicit``: si el usuario pertenece a varias empresas y no envía
      ``company_id`` no se elige ninguna automáticamente (evita ambigüedad entre tenants).
    """
    user = request.user
    company_id = _requested_company_id(request)
    is_superadmin = bool(getattr(user, "is_superuser", False) or getattr(user, "admin_role", "") == "superadmin")

    # Allow superadmin to operate Nuvvi's own Casa de Software issuer company directly
    if company_id and is_superadmin:
        try:
            uuid.UUID(company_id)
        except ValueError:
            raise PermissionDenied("No tienes autorización para operar sobre esta empresa.")
        platform_company = (
            Company.objects.select_related("tenant")
            .filter(pk=company_id, is_platform_issuer=True, archived_at__isnull=True)
            .first()
        )
        if platform_company:
            return platform_company, platform_company.tenant, TenantUser.Role.OWNER

    companies = authorized_companies(user)

    if company_id:
        try:
            uuid.UUID(company_id)
        except ValueError:
            raise PermissionDenied("No tienes autorización para operar sobre esta empresa.")
        company = companies.filter(pk=company_id).first()
        if not company:
            raise PermissionDenied("No tienes autorización para operar sobre esta empresa.")
    else:
        listed = list(companies[:2])
        if not listed:
            raise PermissionDenied("No tienes una empresa activa asociada.")
        if require_explicit and len(listed) > 1:
            raise ValidationError({"company_id": "Indica la empresa sobre la que deseas operar."})
        company = listed[0]

    if company.owner_user_id == user.id:
        role = TenantUser.Role.OWNER
    else:
        membership = TenantUser.objects.filter(tenant=company.tenant, user=user, is_active=True).first()
        if not membership:
            raise PermissionDenied("No tienes autorización para operar sobre esta empresa.")
        role = membership.role

    if allowed_roles is not None and role not in allowed_roles:
        raise PermissionDenied(denied_message)
    return company, company.tenant, role
