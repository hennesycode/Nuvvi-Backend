from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from . import catalogs
from .domain import ancestors_of, depth_of, validate_hierarchy
from .models import InventorySettings, InventoryUnit, StorageLocation, Warehouse
from apps.tenants.models import Tenant

DEFAULT_WAREHOUSE_CODE = "PRINCIPAL"
DEFAULT_LOCATION_CODE = "PRINCIPAL"


def ensure_default_location(warehouse, *, created_by=None):
    """Garantiza exactamente una ubicación predeterminada activa en el almacén.

    Devuelve ``(location, created, promoted)``. Reutiliza una ubicación raíz activa
    existente; nunca reactiva ni reutiliza una ubicación desactivada.
    """
    current = StorageLocation.objects.filter(warehouse=warehouse, is_default=True).first()
    if current is not None:
        return current, False, False
    location = (
        StorageLocation.objects.filter(warehouse=warehouse, is_active=True, parent__isnull=True)
        .order_by("id")
        .first()
    )
    created = False
    if location is None:
        code = DEFAULT_LOCATION_CODE
        suffix = 1
        while StorageLocation.objects.filter(warehouse=warehouse, code=code).exists():
            suffix += 1
            code = f"{DEFAULT_LOCATION_CODE}-{suffix}"
        location = StorageLocation.objects.create(
            warehouse=warehouse,
            company=warehouse.company,
            code=code,
            name="Ubicación principal",
            location_type=StorageLocation.TYPE_STORAGE,
            created_by=created_by,
        )
        created = True
    location.is_default = True
    location.save(update_fields=["is_default", "updated_at"])
    return location, created, True


def initialize_inventory(*, company, audit=None):
    """Crea (una sola vez) preferencias, almacén y ubicación principal y unidades habituales.

    Es idempotente: ejecutarla varias veces o de forma concurrente no genera duplicados.
    """
    catalog = catalogs.fetch_inventory_catalogs(company.environment).get("quantity_units") or []
    return _initialize_locked(company=company, catalog=catalog, audit=audit)


@transaction.atomic
def _initialize_locked(*, company, catalog, audit=None):
    if company.tenant_id is None:
        raise ValidationError({"detail": "La empresa no tiene un tenant asociado; no es posible inicializar el inventario."})
    Tenant.objects.select_for_update().get(pk=company.tenant_id)
    created = {"settings": False, "warehouse": False, "location": False, "units": 0, "effects": [], "warnings": []}

    settings_obj, was_created = InventorySettings.objects.select_for_update().get_or_create(company=company)
    created["settings"] = was_created

    warehouse = Warehouse.objects.filter(company=company, is_default=True).first()
    if warehouse is None:
        warehouse = Warehouse.objects.filter(company=company, is_active=True).order_by("id").first()
        if warehouse is not None:
            warehouse.is_default = True
            warehouse.save(update_fields=["is_default", "updated_at"])
            created["effects"].append("almacen_existente_predeterminado")
        else:
            code = DEFAULT_WAREHOUSE_CODE
            suffix = 1
            while Warehouse.objects.filter(company=company, code=code).exists():
                suffix += 1
                code = f"{DEFAULT_WAREHOUSE_CODE}-{suffix}"
            warehouse = Warehouse.objects.create(
                company=company, code=code, name="Bodega principal",
                warehouse_type=Warehouse.TYPE_WAREHOUSE, is_default=True,
            )
            created["warehouse"] = True

    _location, loc_created, promoted = ensure_default_location(warehouse)
    created["location"] = loc_created
    if promoted:
        created["effects"].append("ubicacion_predeterminada")

    for item in catalog:
        unit_id, code, name = catalogs.unit_identity(item)
        if not unit_id or code not in catalogs.DEFAULT_UNIT_CODES:
            continue
        _unit, unit_created = InventoryUnit.objects.get_or_create(
            company=company, matias_unit_id=unit_id, defaults={"code": code, "name": name},
        )
        created["units"] += int(unit_created)

    update_fields = []
    if settings_obj.default_warehouse_id is None:
        settings_obj.default_warehouse = warehouse
        update_fields.append("default_warehouse")
    if settings_obj.default_unit_id is None:
        preferred = InventoryUnit.objects.filter(company=company, is_active=True, is_default=True).first() \
            or InventoryUnit.objects.filter(company=company, is_active=True).order_by("code").filter(code="94").first() \
            or InventoryUnit.objects.filter(company=company, is_active=True).order_by("id").first()
        if preferred:
            if not InventoryUnit.objects.filter(company=company, is_default=True).exists():
                preferred.is_default = True
                preferred.save(update_fields=["is_default", "updated_at"])
            settings_obj.default_unit = preferred
            update_fields.append("default_unit")
            created["effects"].append("unidad_predeterminada")
    if not catalog:
        created["warnings"].append("El catálogo de unidades no está disponible; configura una unidad antes de completar la inicialización.")
    if not settings_obj.default_unit_id:
        created["warnings"].append("No hay unidad predeterminada; la inicialización está incompleta.")
    if settings_obj.initialized_at is None and settings_obj.default_unit_id:
        settings_obj.initialized_at = timezone.now()
        update_fields.append("initialized_at")
    if update_fields:
        settings_obj.save(update_fields=update_fields + ["updated_at"])
    if audit is not None:
        audit(settings_obj, created)
    return created, settings_obj
