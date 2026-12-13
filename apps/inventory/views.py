from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import APIException, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.audit.models import AuditLog
from apps.audit.services import write_audit_log
from apps.tenants.models import Tenant
from apps.tenants.portal_access import INVENTORY_MANAGE_ROLES, resolve_portal_company
from . import catalogs, services
from .models import InventorySettings, InventoryUnit, ProductAttribute, ProductBrand, ProductCategory, StorageLocation, Warehouse
from .serializers import AttributeSerializer, BrandSerializer, CategorySerializer, LocationSerializer, SettingsSerializer, UnitSerializer, WarehouseSerializer


class PortalMixin:
    permission_classes = [IsAuthenticated]

    def portal(self):
        if not hasattr(self, "_portal"):
            self._portal = resolve_portal_company(
                self.request, allowed_roles=INVENTORY_MANAGE_ROLES if self.request.method not in ("GET", "HEAD", "OPTIONS") else None,
                require_explicit=True,
            )
        return self._portal

    def context(self):
        company, tenant, _ = self.portal()
        return {"request": self.request, "tenant": tenant, "company": company, "environment": company.environment}

    def audit(self, obj, verb, details=None):
        company, tenant, _ = self.portal()
        entry = write_audit_log(request=self.request, tenant=tenant, action=f"inventario_{verb}",
                                entity=f"inventory.{type(obj).__name__}", entity_id=obj.pk,
                                status=AuditLog.STATUS_SUCCESS, message=f"Inventario: {verb}.",
                                metadata={"company_id": str(company.pk), **(details or {})})
        if entry is None:
            raise AuditUnavailable()


class AuditUnavailable(APIException):
    status_code = 503
    default_detail = "No se pudo registrar la auditoría; no se guardaron cambios."
    default_code = "audit_unavailable"


class InventoryPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = "page_size"
    max_page_size = 100


class InventoryViewSet(PortalMixin, viewsets.ModelViewSet):
    http_method_names = ["get", "post", "patch", "head", "options"]
    pagination_class = InventoryPagination

    def get_queryset(self):
        company, _, _ = self.portal()
        qs = self.serializer_class.Meta.model.objects.filter(company=company)
        active = self.request.query_params.get("is_active")
        if active in ("true", "1", "false", "0"):
            qs = qs.filter(is_active=active in ("true", "1"))
        search = self.request.query_params.get("search", "").strip()
        if search:
            qs = qs.filter(Q(name__icontains=search))
        return qs

    def get_serializer_context(self):
        return self.context()

    def _write(self, callback):
        _, tenant, _ = self.portal()
        try:
            with transaction.atomic():
                Tenant.objects.select_for_update().get(pk=tenant.pk)
                return callback()
        except DjangoValidationError as exc:
            # Invariantes de dominio (models.clean) también protegen escrituras que
            # no pasan por las validaciones de campo del serializador.
            raise ValidationError(exc.message_dict if hasattr(exc, "message_dict") else exc.messages)
        except IntegrityError:
            raise ValidationError({"detail": "Ya existe un registro con esos datos."})

    def create(self, request, *args, **kwargs):
        return self._write(lambda: super(InventoryViewSet, self).create(request, *args, **kwargs))

    def update(self, request, *args, **kwargs):
        return self._write(lambda: super(InventoryViewSet, self).update(request, *args, **kwargs))

    def perform_create(self, serializer):
        obj = serializer.save(company=self.portal()[0], created_by=self.request.user)
        details = {"fields": sorted(serializer.validated_data.keys())}
        if isinstance(obj, Warehouse):
            details["effects"] = ["ubicacion_principal_creada"]
        self.audit(obj, "creado", details)

    def perform_update(self, serializer):
        obj = serializer.save()
        self.audit(obj, "actualizado", {"fields": sorted(serializer.validated_data.keys())})

    @action(detail=True, methods=["post"], url_path="toggle-active")
    def toggle_active(self, request, pk=None):
        def change():
            obj = self.get_object()
            blocker = obj.deactivation_blocker() if obj.is_active else obj.activation_blocker()
            if blocker:
                raise ValidationError({"detail": blocker})
            obj.is_active = not obj.is_active
            obj.save(update_fields=["is_active", "updated_at"])
            self.audit(obj, "estado_actualizado", {"is_active": obj.is_active})
            return Response(self.get_serializer(obj).data)
        return self._write(change)

    @action(detail=True, methods=["post"], url_path="set-default")
    def set_default(self, request, pk=None):
        def change():
            obj = self.get_object()
            if not isinstance(obj, (Warehouse, StorageLocation, InventoryUnit)):
                raise ValidationError({"detail": "Este recurso no admite predeterminados."})
            if not obj.is_active:
                raise ValidationError({"detail": "El registro debe estar activo."})
            qs = type(obj).objects.filter(company=obj.company)
            if isinstance(obj, StorageLocation):
                qs = qs.filter(warehouse=obj.warehouse)
            qs.filter(is_default=True).update(is_default=False)
            obj.is_default = True
            obj.save(update_fields=["is_default", "updated_at"])
            if isinstance(obj, (Warehouse, InventoryUnit)):
                settings, _ = InventorySettings.objects.get_or_create(company=obj.company)
                field = "default_warehouse" if isinstance(obj, Warehouse) else "default_unit"
                setattr(settings, field, obj)
                settings.save(update_fields=[field, "updated_at"])
            self.audit(obj, "predeterminado", {"effects": ["predeterminado_anterior_reemplazado"]})
            return Response(self.get_serializer(obj).data)
        return self._write(change)


class CategoryViewSet(InventoryViewSet):
    serializer_class = CategorySerializer


class BrandViewSet(InventoryViewSet):
    serializer_class = BrandSerializer


class WarehouseViewSet(InventoryViewSet):
    serializer_class = WarehouseSerializer


class LocationViewSet(InventoryViewSet):
    serializer_class = LocationSerializer

    def get_queryset(self):
        qs = super().get_queryset()
        warehouse = self.request.query_params.get("warehouse")
        return qs.filter(warehouse_id=warehouse) if warehouse and warehouse.isdigit() else qs.none() if warehouse else qs


class AttributeViewSet(InventoryViewSet):
    serializer_class = AttributeSerializer


class UnitViewSet(InventoryViewSet):
    serializer_class = UnitSerializer


class SettingsView(PortalMixin, APIView):
    def get(self, request):
        company, _, _ = self.portal()
        obj = InventorySettings.objects.filter(company=company).first() or InventorySettings(company=company)
        return Response(SettingsSerializer(obj, context=self.context()).data)

    def patch(self, request):
        company, tenant, _ = self.portal()
        with transaction.atomic():
            Tenant.objects.select_for_update().get(pk=tenant.pk)
            obj, _ = InventorySettings.objects.get_or_create(company=company)
            serializer = SettingsSerializer(obj, data=request.data, partial=True, context=self.context())
            serializer.is_valid(raise_exception=True)
            data = serializer.validated_data
            for field, model in (("default_warehouse", Warehouse), ("default_unit", InventoryUnit)):
                if field in data:
                    model.objects.filter(company=company, is_default=True).update(is_default=False)
                    if data[field]:
                        model.objects.filter(pk=data[field].pk, company=company).update(is_default=True)
            try:
                obj = serializer.save()
            except DjangoValidationError as exc:
                raise ValidationError(exc.message_dict if hasattr(exc, "message_dict") else exc.messages)
            self.audit(obj, "configuracion_actualizada", {"fields": sorted(data.keys())})
            return Response(serializer.data)


class InitializeView(PortalMixin, APIView):
    def post(self, request):
        company, tenant, _ = self.portal()
        result, obj = services.initialize_inventory(
            company=company,
            audit=lambda settings, result: self.audit(settings, "inicializado", {
                "created": {k: v for k, v in result.items() if k != "warnings"},
                "warning_count": len(result["warnings"]),
            }),
        )
        return Response({"created": result, "settings": SettingsSerializer(obj, context=self.context()).data})


class CatalogsView(PortalMixin, APIView):
    def get(self, request):
        company, _, _ = self.portal()
        return Response(catalogs.fetch_inventory_catalogs(company.environment))


class ValidationView(PortalMixin, APIView):
    """Disponibilidad en tiempo real de nombres/códigos dentro de la empresa activa."""

    def get(self, request):
        company, _, _ = self.portal()
        resource = (request.query_params.get("resource") or "").strip()
        field = (request.query_params.get("field") or "").strip()
        value = request.query_params.get("value") or ""
        exclude = (request.query_params.get("exclude") or "").strip()
        exclude_id = None
        if exclude:
            try:
                exclude_id = int(exclude)
            except ValueError:
                raise ValidationError({"exclude": "El identificador a excluir no es válido."})

        parent = None
        if resource == "categories":
            parent_id = (request.query_params.get("parent") or "").strip()
            if parent_id:
                parent = ProductCategory.objects.filter(pk=parent_id, company=company).first()
                if parent is None:
                    raise ValidationError({"parent": "La categoría padre no es válida."})

        warehouse = None
        if resource == "locations":
            warehouse_id = (request.query_params.get("warehouse") or "").strip()
            if not warehouse_id:
                raise ValidationError({"warehouse": "Selecciona un almacén."})
            warehouse = Warehouse.objects.filter(pk=warehouse_id, company=company).first()
            if warehouse is None:
                raise ValidationError({"warehouse": "El almacén no es válido."})

        result = services.check_availability(
            company=company,
            resource=resource,
            field=field,
            value=value,
            exclude_id=exclude_id,
            parent=parent,
            warehouse=warehouse,
        )
        return Response(result)
