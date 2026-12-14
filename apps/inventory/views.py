import logging
from decimal import Decimal

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.db.models import Count, Min, OuterRef, Prefetch, Q, Subquery, Sum, Case, When, F, DecimalField, ExpressionWrapper
from django.db.models.functions import Coalesce
from django.utils.dateparse import parse_date
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_view
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import APIException, MethodNotAllowed, NotFound, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.audit.models import AuditLog
from apps.audit.services import write_audit_log
from apps.media import services as media_services
from apps.tenants.models import Tenant
from apps.tenants.portal_access import INVENTORY_MANAGE_ROLES, resolve_portal_company
from . import catalogs, product_domain, product_services, services
from .models import InventorySettings, InventoryUnit, ProductAttribute, ProductBrand, ProductCategory, StorageLocation, Warehouse
from .models import Product, ProductImage, ProductVariant
from .product_serializers import (
    PriceHistorySerializer,
    ProductDetailSerializer,
    ProductImageSerializer,
    ProductImageUploadSerializer,
    ProductListSerializer,
    ProductWriteSerializer,
)
from .serializers import AttributeSerializer, BrandSerializer, CategorySerializer, LocationSerializer, SettingsSerializer, UnitSerializer, WarehouseSerializer
from .models import StockBalance, StockMovement, StockMovementLine
from . import stock_services
from .stock_serializers import (
    StockBalanceSerializer,
    StockMovementSerializer,
    StockMovementInputSerializer,
    StockReversalInputSerializer,
    StockKardexResponseSerializer,
    StockTransferSerializer,
    StockTransferInputSerializer,
)

logger = logging.getLogger("django")


class PortalMixin:
    permission_classes = [IsAuthenticated]

    def portal(self):
        if not hasattr(self, "_portal"):
            allowed_roles = None
            if (
                self.request.method not in ("GET", "HEAD", "OPTIONS")
                and self.requires_manage_role()
            ):
                allowed_roles = INVENTORY_MANAGE_ROLES
            self._portal = resolve_portal_company(
                self.request,
                allowed_roles=allowed_roles,
                require_explicit=True,
            )
        return self._portal

    def requires_manage_role(self):
        """Las escrituras de inventario exigen un rol de gestión."""
        return True

    def context(self):
        company, tenant, _ = self.portal()
        return {"request": self.request, "tenant": tenant, "company": company, "environment": company.environment}

    def current_role(self):
        return self.portal()[2]

    def show_costs(self):
        return product_domain.allowed_roles_can_view_costs(self.current_role())

    def get_serializer_context(self):
        if getattr(self, "swagger_fake_view", False):
            return {"request": self.request}
        context = self.context()
        context["show_costs"] = self.show_costs()
        return context

    def audit(self, obj, verb, details=None):
        company, tenant, _ = self.portal()
        entry = write_audit_log(request=self.request, tenant=tenant, action=f"inventario_{verb}",
                                entity=f"inventory.{type(obj).__name__}", entity_id=obj.pk,
                                status=AuditLog.STATUS_SUCCESS, message=f"Inventario: {verb}.",
                                metadata={"company_id": str(company.pk), **(details or {})})
        if entry is None:
            raise AuditUnavailable()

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


class StockPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = "page_size"
    max_page_size = 100


class StockMovementViewSet(PortalMixin, viewsets.ReadOnlyModelViewSet):
    serializer_class = StockMovementSerializer
    pagination_class = StockPagination
    http_method_names = ["get", "post", "head", "options"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return StockMovement.objects.none()
        qs = StockMovement.objects.filter(company=self.portal()[0]).select_related(
            "reversal_of", "source_location", "destination_location"
        ).prefetch_related(
            Prefetch("lines", queryset=StockMovementLine.objects.select_related("variant__product", "location"))
        )
        line_filters = {}
        for param in ("variant", "location"):
            value = self.request.query_params.get(param)
            if value:
                if not value.isdigit():
                    raise ValidationError({param: "Debe ser un identificador numérico."})
                line_filters[f"lines__{param}_id"] = value
        warehouse = self.request.query_params.get("warehouse")
        if warehouse:
            if not warehouse.isdigit():
                raise ValidationError({"warehouse": "Debe ser un identificador numérico."})
            line_filters["lines__location__warehouse_id"] = warehouse
        if line_filters:
            qs = qs.filter(**line_filters).distinct()
        search = self.request.query_params.get("search", "").strip()
        if search:
            qs = qs.filter(Q(reason__icontains=search) | Q(reference__icontains=search) |
                           Q(lines__variant__sku__icontains=search) |
                           Q(lines__variant__product__name__icontains=search)).distinct()
        ordering = self.request.query_params.get("ordering", "-id")
        if ordering not in ("id", "-id", "sequence", "-sequence", "confirmed_at", "-confirmed_at"):
            raise ValidationError({"ordering": "Orden no permitido."})
        qs = qs.order_by(ordering, "id")
        for param in ("status", "movement_type"):
            value = self.request.query_params.get(param)
            if value:
                choices = StockMovement.STATUSES if param == "status" else StockMovement.TYPES
                if value not in dict(choices):
                    raise ValidationError({param: "Valor inválido."})
                qs = qs.filter(**{param: value})
        for param, lookup in (("date_from", "confirmed_at__date__gte"), ("date_to", "confirmed_at__date__lte")):
            value = self.request.query_params.get(param)
            if value:
                try:
                    date = parse_date(value)
                except ValueError:
                    date = None
                if date is None:
                    raise ValidationError({param: "Fecha inválida; usa AAAA-MM-DD."})
                qs = qs.filter(**{lookup: date})
        return qs

    @extend_schema(request=StockMovementInputSerializer, responses={201: StockMovementSerializer})
    def create(self, request):
        serializer = StockMovementInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        def change():
            movement = stock_services.create_draft(company=self.portal()[0], actor=request.user, data=serializer.validated_data)
            self.audit(movement, "stock_borrador_creado")
            return movement
        movement = self._write(change)
        return Response(self.get_serializer(movement).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["post"])
    def confirm(self, request, pk=None):
        original = self.get_object()
        company, tenant, _ = self.portal()
        movement = self._write(lambda: stock_services.confirm(
            company=company, tenant=tenant, movement_id=original.pk, actor=request.user,
            audit=lambda obj: self.audit(obj, "stock_movimiento_confirmado"),
        ))
        return Response(self.get_serializer(movement).data)

    @extend_schema(request=StockReversalInputSerializer, responses={201: StockMovementSerializer})
    @action(detail=True, methods=["post"])
    def reverse(self, request, pk=None):
        original = self.get_object()
        serializer = StockReversalInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        company, tenant, _ = self.portal()
        movement = self._write(lambda: stock_services.reverse(
            company=company, tenant=tenant, actor=request.user, movement_id=original.pk,
            reason=serializer.validated_data["reason"], audit=lambda obj: self.audit(obj, "stock_movimiento_revertido"),
        ))
        return Response(self.get_serializer(movement).data, status=status.HTTP_201_CREATED)


class StockBalanceViewSet(PortalMixin, viewsets.ReadOnlyModelViewSet):
    serializer_class = StockBalanceSerializer
    pagination_class = StockPagination

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return StockBalance.objects.none()
        qs = StockBalance.objects.filter(company=self.portal()[0]).select_related("variant__product", "location")
        for param in ("variant", "location", "warehouse"):
            value = self.request.query_params.get(param)
            if value:
                if not value.isdigit():
                    raise ValidationError({param: "Debe ser un identificador numérico."})
                lookup = "location__warehouse_id" if param == "warehouse" else f"{param}_id"
                qs = qs.filter(**{lookup: value})
        search = self.request.query_params.get("search", "").strip()
        if search:
            qs = qs.filter(Q(variant__sku__icontains=search) | Q(variant__product__name__icontains=search))
        return qs.order_by("variant_id", "location_id")


class StockKardexView(PortalMixin, APIView):
    """Libro por variante; la apertura ignora filtros descriptivos del periodo."""

    @extend_schema(
        parameters=[
            OpenApiParameter("variant", OpenApiTypes.INT, OpenApiParameter.QUERY, required=True),
            OpenApiParameter("location", OpenApiTypes.INT, OpenApiParameter.QUERY),
            OpenApiParameter("warehouse", OpenApiTypes.INT, OpenApiParameter.QUERY),
            OpenApiParameter("date_from", OpenApiTypes.DATE, OpenApiParameter.QUERY),
            OpenApiParameter("date_to", OpenApiTypes.DATE, OpenApiParameter.QUERY),
            OpenApiParameter("movement_type", OpenApiTypes.STR, OpenApiParameter.QUERY),
            OpenApiParameter("search", OpenApiTypes.STR, OpenApiParameter.QUERY),
            OpenApiParameter("ordering", OpenApiTypes.STR, OpenApiParameter.QUERY),
            OpenApiParameter("page", OpenApiTypes.INT, OpenApiParameter.QUERY),
            OpenApiParameter("page_size", OpenApiTypes.INT, OpenApiParameter.QUERY),
        ],
        responses={200: StockKardexResponseSerializer},
    )
    def get(self, request):
        company = self.portal()[0]
        variant = request.query_params.get("variant", "")
        if not variant.isdigit():
            raise ValidationError({"variant": "Selecciona una variante."})
        if not ProductVariant.objects.filter(company=company, pk=variant).exists():
            raise NotFound("La variante no existe en esta empresa.")
        base = StockMovementLine.objects.filter(
            movement__company=company, variant_id=variant,
            movement__status__in=[StockMovement.CONFIRMED, StockMovement.REVERSED],
        ).select_related(
            "movement__reversal_of",
            "movement__source_location",
            "movement__destination_location",
            "location",
            "variant",
        )
        for param in ("location", "warehouse"):
            value = request.query_params.get(param)
            if value:
                if not value.isdigit():
                    raise ValidationError({param: "Debe ser un identificador numérico."})
                base = base.filter(**{("location_id" if param == "location" else "location__warehouse_id"): value})
        dates = {}
        for param in ("date_from", "date_to"):
            value = request.query_params.get(param)
            if value:
                try:
                    dates[param] = parse_date(value)
                except ValueError:
                    dates[param] = None
                if dates[param] is None:
                    raise ValidationError({param: "Fecha inválida; usa AAAA-MM-DD."})
        if dates.get("date_from") and dates.get("date_to") and dates["date_from"] > dates["date_to"]:
            raise ValidationError({"date_to": "La fecha final precede a la inicial."})
        signed = Case(
            When(direction=StockMovementLine.DIRECTION_OUT,
                 then=ExpressionWrapper(-F("quantity"), output_field=DecimalField(max_digits=18, decimal_places=3))),
            default=F("quantity"), output_field=DecimalField(max_digits=18, decimal_places=3),
        )
        opening = base.filter(movement__confirmed_at__date__lt=dates["date_from"]).aggregate(total=Sum(signed))["total"] if dates.get("date_from") else None
        rows = base
        if dates.get("date_from"):
            rows = rows.filter(movement__confirmed_at__date__gte=dates["date_from"])
        if dates.get("date_to"):
            rows = rows.filter(movement__confirmed_at__date__lte=dates["date_to"])
        # Los filtros descriptivos solo ocultan filas; nunca alteran el saldo físico.
        period_totals = rows.annotate(delta=signed).aggregate(
            entries=Sum(Case(When(delta__gt=0, then=F("delta")), default=0,
                             output_field=DecimalField(max_digits=18, decimal_places=3))),
            exits=Sum(Case(When(delta__lt=0, then=-F("delta")), default=0,
                           output_field=DecimalField(max_digits=18, decimal_places=3))),
        )
        current = base.aggregate(total=Sum(signed))["total"] or Decimal("0")
        kind = request.query_params.get("movement_type")
        if kind:
            if kind not in dict(StockMovement.TYPES):
                raise ValidationError({"movement_type": "Valor inválido."})
            rows = rows.filter(movement__movement_type=kind)
        search = request.query_params.get("search", "").strip()
        if search:
            rows = rows.filter(Q(movement__reference__icontains=search) | Q(movement__reason__icontains=search) | Q(movement__observations__icontains=search))
        ordering = request.query_params.get("ordering", "sequence")
        if ordering not in ("sequence", "-sequence"):
            raise ValidationError({"ordering": "Usa sequence o -sequence."})
        rows = rows.annotate(signed_quantity=signed).order_by(("movement__sequence" if ordering == "sequence" else "-movement__sequence"), "id")
        paginator = StockPagination()
        page = paginator.paginate_queryset(rows, request, view=self)
        from .stock_serializers import StockKardexLineSerializer
        result = paginator.get_paginated_response(StockKardexLineSerializer(page, many=True).data)
        opening = opening or Decimal("0")
        entries = period_totals["entries"] or Decimal("0")
        exits = period_totals["exits"] or Decimal("0")
        result.data.update({
            "opening_balance": format(opening, ".3f"),
            "total_entries": format(entries, ".3f"),
            "total_exits": format(exits, ".3f"),
            "closing_balance": format(opening + entries - exits, ".3f"),
            "current_balance": format(current, ".3f"),
        })
        return result


class StockTransferViewSet(PortalMixin, viewsets.ReadOnlyModelViewSet):
    """Traslados entre ubicaciones de la misma empresa sobre el libro existente."""

    serializer_class = StockTransferSerializer
    pagination_class = StockPagination
    http_method_names = ["get", "post", "head", "options"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return StockMovement.objects.none()
        qs = StockMovement.objects.filter(
            company=self.portal()[0], movement_type=StockMovement.TRANSFER
        ).select_related(
            "source_location__warehouse",
            "destination_location__warehouse",
            "reversal_of",
            "created_by",
            "confirmed_by",
        ).prefetch_related(
            Prefetch("lines", queryset=StockMovementLine.objects.select_related("variant__product", "location"))
        )
        for param in ("source", "destination"):
            value = self.request.query_params.get(param)
            if value:
                if not value.isdigit():
                    raise ValidationError({param: "Debe ser un identificador numérico."})
                field = "source_location_id" if param == "source" else "destination_location_id"
                qs = qs.filter(**{field: value})
        status_value = self.request.query_params.get("status")
        if status_value:
            if status_value not in dict(StockMovement.STATUSES):
                raise ValidationError({"status": "Valor inválido."})
            qs = qs.filter(status=status_value)
        search = self.request.query_params.get("search", "").strip()
        if search:
            qs = qs.filter(
                Q(reason__icontains=search)
                | Q(reference__icontains=search)
                | Q(observations__icontains=search)
                | Q(lines__variant__sku__icontains=search)
                | Q(lines__variant__product__name__icontains=search)
            ).distinct()
        for param, lookup in (("date_from", "confirmed_at__date__gte"), ("date_to", "confirmed_at__date__lte")):
            value = self.request.query_params.get(param)
            if value:
                try:
                    date = parse_date(value)
                except ValueError:
                    date = None
                if date is None:
                    raise ValidationError({param: "Fecha inválida; usa AAAA-MM-DD."})
                qs = qs.filter(**{lookup: date})
        ordering = self.request.query_params.get("ordering", "-id")
        if ordering not in ("id", "-id", "sequence", "-sequence", "confirmed_at", "-confirmed_at"):
            raise ValidationError({"ordering": "Orden no permitido."})
        return qs.order_by(ordering, "id")

    @extend_schema(request=StockTransferInputSerializer, responses={201: StockTransferSerializer})
    def create(self, request):
        serializer = StockTransferInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        company, _, _ = self.portal()

        def change():
            movement = stock_services.create_transfer_draft(
                company=company, actor=request.user, data=serializer.validated_data
            )
            self.audit(movement, "traslado_borrador_creado")
            return movement

        movement = self._write(change)
        return Response(self.get_serializer(movement).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["post"])
    def confirm(self, request, pk=None):
        original = self.get_object()
        company, tenant, _ = self.portal()
        movement = self._write(
            lambda: stock_services.confirm(
                company=company,
                tenant=tenant,
                movement_id=original.pk,
                actor=request.user,
                audit=lambda obj: self.audit(obj, "traslado_confirmado"),
            )
        )
        return Response(self.get_serializer(movement).data)

    @extend_schema(request=StockReversalInputSerializer, responses={201: StockTransferSerializer})
    @action(detail=True, methods=["post"])
    def reverse(self, request, pk=None):
        original = self.get_object()
        serializer = StockReversalInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        company, tenant, _ = self.portal()
        movement = self._write(
            lambda: stock_services.reverse(
                company=company,
                tenant=tenant,
                actor=request.user,
                movement_id=original.pk,
                reason=serializer.validated_data["reason"],
                audit=lambda obj: self.audit(obj, "traslado_revertido"),
            )
        )
        return Response(self.get_serializer(movement).data, status=status.HTTP_201_CREATED)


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
        if getattr(self, "swagger_fake_view", False):
            return self.serializer_class.Meta.model.objects.none()
        company, _, _ = self.portal()
        qs = self.serializer_class.Meta.model.objects.filter(company=company)
        active = self.request.query_params.get("is_active")
        if active in ("true", "1", "false", "0"):
            qs = qs.filter(is_active=active in ("true", "1"))
        search = self.request.query_params.get("search", "").strip()
        if search:
            qs = qs.filter(Q(name__icontains=search))
        return qs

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
    @extend_schema(responses=SettingsSerializer)
    def get(self, request):
        company, _, _ = self.portal()
        obj = InventorySettings.objects.filter(company=company).first() or InventorySettings(company=company)
        return Response(SettingsSerializer(obj, context=self.context()).data)

    @extend_schema(request=SettingsSerializer, responses=SettingsSerializer)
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
    @extend_schema(request=None, responses=OpenApiTypes.OBJECT)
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
    @extend_schema(responses=OpenApiTypes.OBJECT)
    def get(self, request):
        company, _, _ = self.portal()
        return Response(catalogs.fetch_inventory_catalogs(company.environment))


class ValidationView(PortalMixin, APIView):
    """Disponibilidad en tiempo real de nombres/códigos dentro de la empresa activa."""

    @extend_schema(responses=OpenApiTypes.OBJECT)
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


@extend_schema_view(
    partial_update=extend_schema(request=ProductWriteSerializer, responses=ProductDetailSerializer),
)
class ProductViewSet(PortalMixin, viewsets.ModelViewSet):
    """Productos, variantes, precios, imágenes y política de stock (Fase 03.3.2)."""

    http_method_names = ["get", "post", "patch", "delete", "head", "options"]
    pagination_class = InventoryPagination
    # Los filtros y el ordenamiento se implementan explícitamente en
    # ``get_queryset`` para traducir ``final_price``/``cost``/``sku`` a
    # anotaciones sobre las variantes.
    filter_backends = []
    lookup_value_regex = r"\d+"
    ordering_fields = {
        "name": "name",
        "-name": "-name",
        "created_at": "created_at",
        "-created_at": "-created_at",
        "updated_at": "updated_at",
        "-updated_at": "-updated_at",
        "final_price": "min_final_price_annotated",
        "-final_price": "-min_final_price_annotated",
        "cost": "min_cost_annotated",
        "-cost": "-min_cost_annotated",
        "sku": "min_sku_annotated",
        "-sku": "-min_sku_annotated",
    }

    MANAGED_ACTIONS = {
        "create", "update", "partial_update", "destroy", "toggle_active", "duplicate",
        "upload_image", "delete_image",
    }

    def requires_manage_role(self):
        return getattr(self, "action", None) in self.MANAGED_ACTIONS

    # ------------------------------------------------------------------ querysets
    def _base_queryset(self):
        company = self.portal()[0]
        primary_image = ProductImage.objects.filter(
            product=OuterRef("pk"), is_primary=True
        ).values("id")[:1]
        variants = (
            ProductVariant.objects.select_related("product")
            .prefetch_related("attribute_values__attribute", "attribute_values__value")
            .order_by("position", "id")
        )
        stock_total = (
            StockBalance.objects.filter(
                company=OuterRef("company_id"), variant__product_id=OuterRef("pk")
            )
            .values("variant__product_id")
            .annotate(total=Sum("quantity"))
            .values("total")
        )
        return (
            Product.objects.filter(company=company)
            .select_related("category", "brand", "unit")
            .prefetch_related(Prefetch("variants", queryset=variants))
            .annotate(
                primary_image_annotated=Subquery(primary_image),
                variant_count_annotated=Count("variants", distinct=True),
                min_final_price_annotated=Min("variants__final_price"),
                min_cost_annotated=Min("variants__cost"),
                min_sku_annotated=Min("variants__sku"),
                total_stock_annotated=Coalesce(
                    Subquery(stock_total, output_field=DecimalField(max_digits=18, decimal_places=3)),
                    Decimal("0.000"),
                    output_field=DecimalField(max_digits=18, decimal_places=3),
                ),
            )
        )

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Product.objects.none()
        queryset = self._base_queryset()
        action = getattr(self, "action", None)
        if action not in (None, "list"):
            queryset = queryset.prefetch_related(
                "taxes",
                Prefetch("images", queryset=ProductImage.objects.select_related("asset")),
                "attribute_usages__attribute",
                "stock_policy",
            )
        if action != "list":
            return queryset

        params = self.request.query_params
        search = (params.get("search") or "").strip()
        if search:
            queryset = queryset.filter(
                Q(name__icontains=search)
                | Q(commercial_reference__icontains=search)
                | Q(model_name__icontains=search)
                | Q(variants__sku__icontains=search)
                | Q(variants__barcode__icontains=search)
            ).distinct()

        for field, lookup in (("category", "category_id"), ("brand", "brand_id"), ("unit", "unit_id")):
            value = self._numeric_param(field)
            if value is not None:
                queryset = queryset.filter(**{lookup: value})

        product_type = (params.get("product_type") or "").strip()
        if product_type:
            if product_type not in dict(Product.TYPE_CHOICES):
                raise ValidationError({"product_type": "El tipo de producto no es válido."})
            queryset = queryset.filter(product_type=product_type)

        has_variants = (params.get("has_variants") or "").strip().lower()
        if has_variants:
            if has_variants not in ("true", "false", "1", "0"):
                raise ValidationError({"has_variants": "Usa true o false."})
            queryset = queryset.filter(
                product_type=Product.TYPE_VARIANT
                if has_variants in ("true", "1")
                else Product.TYPE_SIMPLE
            )

        is_active = (params.get("is_active") or "").strip().lower()
        if is_active:
            if is_active not in ("true", "false", "1", "0"):
                raise ValidationError({"is_active": "Usa true o false."})
            queryset = queryset.filter(is_active=is_active in ("true", "1"))

        ordering = [part.strip() for part in (params.get("ordering") or "").split(",") if part.strip()]
        if ordering:
            mapped = []
            for part in ordering:
                if part not in self.ordering_fields:
                    raise ValidationError(
                        {
                            "ordering": "Orden permitido: " + ", ".join(sorted(self.ordering_fields)) + "."
                        }
                    )
                mapped.append(self.ordering_fields[part])
            queryset = queryset.order_by(*mapped, "id")
        else:
            queryset = queryset.order_by("name", "id")
        queryset = queryset.prefetch_related(
            Prefetch(
                "images",
                queryset=ProductImage.objects.filter(is_primary=True).select_related("asset"),
                to_attr="_primary_images",
            )
        )
        return queryset

    def _numeric_param(self, name):
        raw = (self.request.query_params.get(name) or "").strip()
        if not raw:
            return None
        try:
            return int(raw)
        except ValueError:
            raise ValidationError({name: "Debe ser un identificador numérico."})

    def get_serializer_class(self):
        if getattr(self, "action", None) == "list":
            return ProductListSerializer
        return ProductDetailSerializer

    @staticmethod
    def _fresh(product):
        """Descarta las relaciones precargadas antes de serializar tras una mutación."""
        product.refresh_from_db()
        product._prefetched_objects_cache = {}
        return product

    # ------------------------------------------------------------------ CRUD
    @extend_schema(request=ProductWriteSerializer, responses={201: ProductDetailSerializer})
    def create(self, request, *args, **kwargs):
        def change():
            company, tenant, _ = self.portal()
            serializer = ProductWriteSerializer(
                data=request.data, context=self.get_serializer_context()
            )
            serializer.is_valid(raise_exception=True)
            product = product_services.ProductWriteService().create_product(
                company=company,
                tenant=tenant,
                actor=request.user,
                data=serializer.validated_data,
                audit_movement=lambda obj: self.audit(obj, "stock_movimiento_confirmado"),
            )
            product = self.get_queryset().get(pk=product.pk)
            self.audit(
                product,
                "producto_creado",
                {"variant_count": product.variants.count(), "fields": sorted(serializer.validated_data)},
            )
            return Response(
                ProductDetailSerializer(product, context=self.get_serializer_context()).data,
                status=status.HTTP_201_CREATED,
            )

        return self._write(change)

    @extend_schema(request=ProductWriteSerializer, responses=ProductDetailSerializer)
    def update(self, request, *args, **kwargs):
        def change():
            product = self.get_object()
            serializer = ProductWriteSerializer(
                instance=product,
                data=request.data,
                partial=True,
                context=self.get_serializer_context(),
            )
            serializer.is_valid(raise_exception=True)
            product = product_services.ProductWriteService().update_product(
                product=product, actor=request.user, data=serializer.validated_data
            )
            product = self.get_queryset().get(pk=product.pk)
            self.audit(
                product,
                "producto_actualizado",
                {"fields": sorted(serializer.validated_data.keys())},
            )
            return Response(
                ProductDetailSerializer(product, context=self.get_serializer_context()).data
            )

        return self._write(change)

    def destroy(self, request, *args, **kwargs):
        raise MethodNotAllowed("DELETE", detail="Los productos no se eliminan; desactívalos.")

    # ------------------------------------------------------------------ actions
    @action(detail=True, methods=["post"], url_path="toggle-active")
    def toggle_active(self, request, pk=None):
        def change():
            product = self.get_object()
            blocker = (
                product.deactivation_blocker() if product.is_active else product.activation_blocker()
            )
            if blocker:
                raise ValidationError({"detail": blocker})
            product.is_active = not product.is_active
            product.save(update_fields=["is_active", "updated_at"])
            product = self.get_queryset().get(pk=product.pk)
            self.audit(product, "producto_estado", {"is_active": product.is_active})
            return Response(
                ProductDetailSerializer(product, context=self.get_serializer_context()).data
            )

        return self._write(change)

    @action(detail=True, methods=["post"], url_path="duplicate")
    def duplicate(self, request, pk=None):
        def change():
            product = self.get_object()
            clone = product_services.ProductWriteService().duplicate_product(
                product=product, actor=request.user
            )
            self.audit(clone, "producto_duplicado", {"source_product_id": product.pk})
            return Response(
                ProductDetailSerializer(clone, context=self.get_serializer_context()).data,
                status=status.HTTP_201_CREATED,
            )

        return self._write(change)

    @action(detail=True, methods=["get"], url_path="price-history")
    def price_history(self, request, pk=None):
        product = self.get_object()
        queryset = product.price_history.select_related("variant").order_by("-created_at", "-id")
        variant_id = self._numeric_param("variant")
        if variant_id is not None:
            queryset = queryset.filter(variant_id=variant_id)
        rows = list(queryset)
        return Response(
            {
                "count": len(rows),
                "results": PriceHistorySerializer(
                    rows, many=True, context=self.get_serializer_context()
                ).data,
            }
        )

    @action(detail=False, methods=["get"], url_path="stats")
    def stats(self, request):
        return Response(product_services.ProductQ.stats(self.portal()[0]))

    @action(detail=False, methods=["get"], url_path="validate")
    def validate_field(self, request):
        exclude = (request.query_params.get("exclude") or "").strip()
        exclude_id = None
        if exclude:
            try:
                exclude_id = int(exclude)
            except ValueError:
                raise ValidationError({"exclude": "El identificador a excluir no es válido."})
        return Response(
            product_services.check_field_availability(
                company=self.portal()[0],
                field=(request.query_params.get("field") or "").strip(),
                value=request.query_params.get("value") or "",
                exclude_variant_id=exclude_id,
            )
        )

    @action(detail=False, methods=["post"], url_path="generate-variants")
    def generate_variants(self, request):
        attributes = request.data.get("attributes")
        if not isinstance(attributes, list):
            raise ValidationError({"attributes": "Envía una lista de atributos con sus valores."})
        return Response(
            product_services.generate_variant_combinations(
                company=self.portal()[0], attributes=attributes
            )
        )

    # ------------------------------------------------------------------ images
    @action(detail=True, methods=["post"], url_path="images")
    def upload_image(self, request, pk=None):
        created_assets = []

        def change():
            product = self.get_object()
            serializer = ProductImageUploadSerializer(
                data=request.data, context=self.get_serializer_context()
            )
            serializer.is_valid(raise_exception=True)
            image = product_services.add_product_image(
                product=product,
                upload=serializer.validated_data["image"],
                alt_text=serializer.validated_data.get("alt_text", ""),
                is_primary=serializer.validated_data.get("is_primary", False),
                actor=request.user,
            )
            created_assets.append(image.asset)
            self.audit(
                product,
                "producto_imagen_creada",
                {"image_id": image.pk, "is_primary": image.is_primary},
            )
            return Response(
                ProductImageSerializer(image).data, status=status.HTTP_201_CREATED
            )

        try:
            return self._write(change)
        except Exception:
            # Si la transacción revierte (p. ej. auditoría no disponible), los objetos
            # ya subidos deben eliminarse para no dejar huérfanos en R2.
            for asset in created_assets:
                try:
                    media_services.delete_asset(asset)
                except Exception:
                    logger.warning("No se pudo compensar el activo de media %s", asset.pk, exc_info=True)
            raise

    @action(detail=True, methods=["post"], url_path=r"images/(?P<image_id>\d+)/replace")
    def replace_image(self, request, pk=None, image_id=None):
        created_assets = []

        def change():
            product = self.get_object()
            image = product.images.filter(pk=image_id).first()
            if image is None:
                raise NotFound("La imagen no existe en este producto.")
            serializer = ProductImageUploadSerializer(
                data=request.data, context=self.get_serializer_context()
            )
            serializer.is_valid(raise_exception=True)
            updated = product_services.replace_product_image(
                image=image,
                upload=serializer.validated_data["image"],
                alt_text=serializer.validated_data.get("alt_text"),
                actor=request.user,
            )
            created_assets.append(updated.asset)
            self.audit(
                product,
                "producto_imagen_reemplazada",
                {"image_id": updated.pk, "asset_id": str(updated.asset_id)},
            )
            return Response(ProductImageSerializer(updated).data)

        try:
            return self._write(change)
        except Exception:
            for asset in created_assets:
                try:
                    media_services.delete_asset(asset)
                except Exception:
                    logger.warning("No se pudo compensar el reemplazo de media %s", asset.pk, exc_info=True)
            raise

    @action(detail=True, methods=["delete"], url_path=r"images/(?P<image_id>\d+)")
    def delete_image(self, request, pk=None, image_id=None):
        def change():
            product = self.get_object()
            image = product.images.filter(pk=image_id).first()
            if image is None:
                raise NotFound("La imagen no existe en este producto.")
            details = {"image_id": image.pk, "was_primary": image.is_primary}
            product_services.delete_product_image(image)
            self.audit(product, "producto_imagen_eliminada", details)
            return Response(status=status.HTTP_204_NO_CONTENT)

        return self._write(change)

    @action(detail=True, methods=["get"], url_path=r"images/(?P<image_id>\d+)/url")
    def image_url(self, request, pk=None, image_id=None):
        product = self.get_object()
        image = product.images.filter(pk=image_id).first()
        if image is None:
            raise NotFound("La imagen no existe en este producto.")
        if not image.asset_id:
            raise NotFound("La imagen no dispone de URL firmada.")
        variant = (request.query_params.get("variant") or "thumbnail").strip().lower()
        if variant not in ("thumbnail", "medium", "full"):
            raise ValidationError({"variant": "Variante no válida."})
        signed = media_services.signed_url(image.asset, variant)
        if not signed:
            return Response(
                {"detail": "El CDN de imágenes no está configurado."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        return Response(signed)

    @action(detail=True, methods=["get"], url_path=r"images/(?P<image_id>\d+)/file")
    def image_file(self, request, pk=None, image_id=None):
        product = self.get_object()
        image = product.images.filter(pk=image_id).first()
        if image is None:
            raise NotFound("La imagen no existe en este producto.")
        thumb = (request.query_params.get("thumb") or "").lower() in ("1", "true", "yes")
        variant = (request.query_params.get("variant") or "").strip().lower() or None
        return product_services.image_file_response(image, thumb=thumb, variant=variant)
