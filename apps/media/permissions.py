"""Autorización del servicio de media: aislamiento por Company y roles de gestión."""
from rest_framework.exceptions import NotFound

from apps.tenants.portal_access import INVENTORY_MANAGE_ROLES, resolve_portal_company

from .models import MediaAsset


def resolve_media_company(request, *, write: bool = False):
    return resolve_portal_company(
        request,
        allowed_roles=INVENTORY_MANAGE_ROLES if write else None,
        require_explicit=True,
    )


def get_authorized_asset(request, asset_id, *, write: bool = False):
    company, tenant, role = resolve_media_company(request, write=write)
    asset = MediaAsset.objects.filter(pk=asset_id, company=company).first()
    if asset is None:
        # 404 para no revelar la existencia de activos de otra empresa.
        raise NotFound("La imagen no existe.")
    return company, tenant, role, asset


def can_manage(role) -> bool:
    return role in INVENTORY_MANAGE_ROLES
