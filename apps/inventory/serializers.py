import re

from django.db import transaction
from django.utils.text import slugify
from rest_framework import serializers
from rest_framework.exceptions import ValidationError

from . import catalogs, services
from .models import (
    InventorySettings, InventoryUnit, ProductAttribute, ProductAttributeValue, ProductBrand,
    ProductCategory, StorageLocation, Warehouse,
)

HEX_COLOR = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")


class TenantScopedSerializer(serializers.ModelSerializer):
    """Valida referencias contra la empresa autorizada, incluso dentro del mismo tenant."""

    @property
    def tenant(self):
        return self.context["tenant"]

    @property
    def company(self):
        return self.context["company"]

    def _own(self, obj, message):
        if obj is not None and getattr(obj, "company_id", None) != self.company.id:
            raise serializers.ValidationError(message)
        return obj

    def _name_taken(self, queryset, field, value, *, exclude=None):
        qs = queryset.filter(**{f"{field}__iexact": value})
        if exclude is not None and exclude.pk:
            qs = qs.exclude(pk=exclude.pk)
        return qs.exists()


class CategorySerializer(TenantScopedSerializer):
    parent_name = serializers.CharField(source="parent.name", read_only=True, default="")
    path = serializers.SerializerMethodField()
    children_count = serializers.SerializerMethodField()

    class Meta:
        model = ProductCategory
        fields = ["id", "name", "code", "description", "parent", "parent_name", "path", "sort_order",
                  "is_active", "children_count", "created_at", "updated_at"]
        read_only_fields = ["id", "is_active", "created_at", "updated_at"]

    def _map(self):
        cache = self.context.setdefault("_category_map", None)
        if cache is None:
            cache = {c["id"]: c for c in ProductCategory.objects.filter(company=self.company).values("id", "name", "parent_id")}
            self.context["_category_map"] = cache
        return cache

    def get_path(self, obj) -> str:
        mapping, names, seen, current = self._map(), [], set(), obj.id
        while current in mapping and current not in seen:
            seen.add(current)
            names.append(mapping[current]["name"])
            current = mapping[current]["parent_id"]
        return " › ".join(reversed(names))

    def get_children_count(self, obj) -> int:
        return sum(1 for c in self._map().values() if c["parent_id"] == obj.id)

    def validate_name(self, value):
        value = value.strip()
        if len(value) < 2:
            raise serializers.ValidationError("El nombre debe tener al menos 2 caracteres.")
        return value

    def validate_parent(self, value):
        self._own(value, "La categoría padre no es válida.")
        if value is not None and not value.is_active:
            raise serializers.ValidationError("La categoría padre debe estar activa.")
        return value

    def validate(self, attrs):
        parent = attrs.get("parent", getattr(self.instance, "parent", None))
        name = attrs.get("name", getattr(self.instance, "name", ""))
        if "parent" in attrs:
            services.validate_hierarchy(self.instance, parent, max_depth=ProductCategory.MAX_DEPTH, label="categoría")
        siblings = ProductCategory.objects.filter(company=self.company, parent=parent)
        if self._name_taken(siblings, "name", name, exclude=self.instance):
            raise serializers.ValidationError({"name": "Ya existe una categoría con este nombre en el mismo nivel."})
        return attrs


class BrandSerializer(TenantScopedSerializer):
    class Meta:
        model = ProductBrand
        fields = ["id", "name", "description", "is_active", "created_at", "updated_at"]
        read_only_fields = ["id", "is_active", "created_at", "updated_at"]

    def validate_name(self, value):
        value = value.strip()
        if len(value) < 2:
            raise serializers.ValidationError("El nombre debe tener al menos 2 caracteres.")
        if self._name_taken(ProductBrand.objects.filter(company=self.company), "name", value, exclude=self.instance):
            raise serializers.ValidationError("Ya existe una marca con este nombre.")
        return value


class WarehouseSerializer(TenantScopedSerializer):
    locations_count = serializers.SerializerMethodField()
    warehouse_type_label = serializers.CharField(source="get_warehouse_type_display", read_only=True)

    class Meta:
        model = Warehouse
        fields = ["id", "code", "name", "warehouse_type", "warehouse_type_label", "address", "city_name", "phone",
                  "manager_name", "is_default", "is_active", "locations_count", "created_at", "updated_at"]
        read_only_fields = ["id", "is_default", "is_active", "created_at", "updated_at"]
        extra_kwargs = {"code": {"required": False, "allow_blank": True}}

    def get_locations_count(self, obj) -> int:
        return obj.locations.filter(is_active=True).count()

    def validate_name(self, value):
        value = value.strip()
        if len(value) < 2:
            raise serializers.ValidationError("El nombre debe tener al menos 2 caracteres.")
        return value

    def validate_code(self, value):
        value = re.sub(r"\s+", "-", (value or "").strip().upper())
        if value and not re.fullmatch(r"[A-Z0-9][A-Z0-9_-]{0,29}", value):
            raise serializers.ValidationError("El código solo admite letras, números, guion y guion bajo.")
        return value

    def _generate_code(self, warehouse_type):
        prefix = {"store": "TIE", "distribution": "CDI"}.get(warehouse_type, "BOD")
        existing = set(Warehouse.objects.filter(company=self.company).values_list("code", flat=True))
        number = 1
        while f"{prefix}-{number:02d}" in existing:
            number += 1
        return f"{prefix}-{number:02d}"

    def validate(self, attrs):
        code = attrs.get("code") or (self.instance.code if self.instance else "")
        if not code:
            code = attrs["code"] = self._generate_code(attrs.get("warehouse_type", Warehouse.TYPE_WAREHOUSE))
        taken = Warehouse.objects.filter(company=self.company, code=code)
        if self.instance:
            taken = taken.exclude(pk=self.instance.pk)
        if taken.exists():
            raise serializers.ValidationError({"code": "Ya existe un almacén con este código."})
        return attrs

    @transaction.atomic
    def create(self, validated_data):
        warehouse = super().create(validated_data)
        # Todo almacén nace con una ubicación predeterminada utilizable, aunque ya
        # exista una ubicación desactivada con el código habitual.
        services.ensure_default_location(warehouse, created_by=validated_data.get("created_by"))
        return warehouse


class LocationSerializer(TenantScopedSerializer):
    warehouse_name = serializers.CharField(source="warehouse.name", read_only=True)
    warehouse_code = serializers.CharField(source="warehouse.code", read_only=True)
    parent_name = serializers.CharField(source="parent.name", read_only=True, default="")
    path = serializers.SerializerMethodField()
    location_type_label = serializers.CharField(source="get_location_type_display", read_only=True)

    class Meta:
        model = StorageLocation
        fields = ["id", "warehouse", "warehouse_name", "warehouse_code", "parent", "parent_name", "path", "code",
                  "name", "location_type", "location_type_label", "is_sellable", "is_default", "is_active",
                  "created_at", "updated_at"]
        read_only_fields = ["id", "is_default", "is_active", "created_at", "updated_at"]
        # La unicidad se valida en `validate()` para devolver el mensaje de dominio;
        # el validador automático de DRF responde con un texto genérico.
        validators = []

    def get_path(self, obj) -> str:
        parts = [obj.name] + [a.name for a in services.ancestors_of(obj)]
        return f"{obj.warehouse.name} › " + " › ".join(reversed(parts))

    def validate_warehouse(self, value):
        self._own(value, "El almacén no es válido.")
        if self.instance and value.pk != self.instance.warehouse_id:
            raise serializers.ValidationError("No puedes mover una ubicación a otro almacén.")
        if not value.is_active:
            raise serializers.ValidationError("El almacén debe estar activo.")
        return value

    def validate_parent(self, value):
        self._own(value, "La ubicación padre no es válida.")
        if value is not None and not value.is_active:
            raise serializers.ValidationError("La ubicación padre debe estar activa.")
        return value

    def validate_code(self, value):
        value = re.sub(r"\s+", "-", value.strip().upper())
        if not re.fullmatch(r"[A-Z0-9][A-Z0-9_.-]{0,39}", value):
            raise serializers.ValidationError("El código solo admite letras, números, punto, guion y guion bajo.")
        return value

    def validate(self, attrs):
        warehouse = attrs.get("warehouse", getattr(self.instance, "warehouse", None))
        parent = attrs.get("parent", getattr(self.instance, "parent", None))
        if parent is not None and parent.warehouse_id != warehouse.id:
            raise serializers.ValidationError({"parent": "La ubicación padre debe pertenecer al mismo almacén."})
        if "parent" in attrs:
            services.validate_hierarchy(self.instance, parent, max_depth=StorageLocation.MAX_DEPTH, label="ubicación")
        code = attrs.get("code", getattr(self.instance, "code", ""))
        taken = StorageLocation.objects.filter(warehouse=warehouse, code=code)
        if self.instance:
            taken = taken.exclude(pk=self.instance.pk)
        if taken.exists():
            raise serializers.ValidationError({"code": "Ya existe una ubicación con este código en el almacén."})
        return attrs


class AttributeValueSerializer(serializers.ModelSerializer):
    id = serializers.IntegerField(required=False)

    class Meta:
        model = ProductAttributeValue
        fields = ["id", "value", "color_hex", "sort_order", "is_active"]
        extra_kwargs = {"color_hex": {"required": False, "allow_blank": True},
                        "sort_order": {"required": False}, "is_active": {"required": False}}

    def validate_value(self, value):
        value = value.strip()
        if not value:
            raise serializers.ValidationError("El valor no puede estar vacío.")
        return value

    def validate_color_hex(self, value):
        if value and not HEX_COLOR.match(value):
            raise serializers.ValidationError("Color hexadecimal inválido (ej. #1D5FA8).")
        return value


class AttributeSerializer(TenantScopedSerializer):
    values = AttributeValueSerializer(many=True, required=False)
    attribute_type_label = serializers.CharField(source="get_attribute_type_display", read_only=True)

    class Meta:
        model = ProductAttribute
        fields = ["id", "name", "code", "attribute_type", "attribute_type_label", "is_active", "values",
                  "created_at", "updated_at"]
        read_only_fields = ["id", "is_active", "created_at", "updated_at"]
        extra_kwargs = {"code": {"required": False, "allow_blank": True}}

    def validate_name(self, value):
        value = value.strip()
        if len(value) < 2:
            raise serializers.ValidationError("El nombre debe tener al menos 2 caracteres.")
        return value

    def validate_values(self, values):
        seen = set()
        ids = set()
        for item in values:
            key = item["value"].lower()
            if key in seen:
                raise serializers.ValidationError(f"El valor «{item['value']}» está repetido.")
            seen.add(key)
            if item.get("id") in ids:
                raise serializers.ValidationError("No puedes repetir un identificador de valor.")
            if item.get("id"):
                ids.add(item["id"])
        if self.instance:
            for item in values:
                if self.instance.values.filter(value__iexact=item["value"]).exclude(pk=item.get("id")).exists():
                    raise serializers.ValidationError("El valor ya existe en este atributo.")
        return values

    def validate(self, attrs):
        code = slugify(attrs.get("code") or attrs.get("name") or getattr(self.instance, "name", ""))[:60]
        if self.instance and not attrs.get("code"):
            code = self.instance.code
        if not code:
            raise serializers.ValidationError({"code": "No se pudo generar un código para el atributo."})
        taken = ProductAttribute.objects.filter(company=self.company, code=code)
        if self.instance:
            taken = taken.exclude(pk=self.instance.pk)
        if taken.exists():
            raise serializers.ValidationError({"code": "Ya existe un atributo con este código."})
        attrs["code"] = code
        owned_ids = set(self.instance.values.values_list("id", flat=True)) if self.instance else set()
        for item in attrs.get("values", []):
            if item.get("id") and item["id"] not in owned_ids:
                raise serializers.ValidationError({"values": "Uno de los valores no pertenece a este atributo."})
        return attrs

    def _sync_values(self, attribute, values):
        existing = {v.id: v for v in attribute.values.all()}
        for index, item in enumerate(values):
            data = {"value": item["value"], "color_hex": item.get("color_hex", ""),
                    "sort_order": item.get("sort_order", index), "is_active": item.get("is_active", True)}
            if item.get("id") in existing:
                for field, val in data.items():
                    setattr(existing[item["id"]], field, val)
                existing[item["id"]].save()
            else:
                ProductAttributeValue.objects.create(attribute=attribute, **data)

    @transaction.atomic
    def create(self, validated_data):
        values = validated_data.pop("values", [])
        attribute = super().create(validated_data)
        self._sync_values(attribute, values)
        return attribute

    @transaction.atomic
    def update(self, instance, validated_data):
        values = validated_data.pop("values", None)
        attribute = super().update(instance, validated_data)
        if values is not None:
            self._sync_values(attribute, values)
        return attribute


class UnitSerializer(TenantScopedSerializer):
    matias_unit_id = serializers.CharField(max_length=50)
    quantity_precision = serializers.IntegerField(min_value=0, max_value=3, required=False)

    class Meta:
        model = InventoryUnit
        fields = ["id", "matias_unit_id", "code", "name", "alias", "quantity_precision", "is_default", "is_active", "created_at", "updated_at"]
        read_only_fields = ["id", "code", "name", "is_default", "is_active", "created_at", "updated_at"]

    def validate_matias_unit_id(self, value):
        value = str(value).strip()
        if self.instance:
            if value != self.instance.matias_unit_id:
                raise serializers.ValidationError("No puedes cambiar la unidad del catálogo; habilita otra distinta.")
            return value
        catalog = catalogs.fetch_inventory_catalogs(self.context.get("environment", "sandbox")).get("quantity_units")
        if not catalog:
            raise serializers.ValidationError("El catálogo de unidades de MATIAS no está disponible. Sincroniza los catálogos del proveedor.")
        identity = catalogs.find_unit(catalog, value)
        if not identity:
            raise serializers.ValidationError("La unidad no existe en el catálogo oficial de MATIAS.")
        if InventoryUnit.objects.filter(company=self.company, matias_unit_id=value).exists():
            raise serializers.ValidationError("Esta unidad de medida ya está habilitada.")
        self.context["_unit_identity"] = identity
        return value

    def create(self, validated_data):
        _uid, code, name = self.context["_unit_identity"]
        validated_data.update({"code": code, "name": name})
        return super().create(validated_data)


class SettingsSerializer(TenantScopedSerializer):
    default_warehouse_name = serializers.CharField(source="default_warehouse.name", read_only=True, default="")
    default_unit_name = serializers.SerializerMethodField()

    class Meta:
        model = InventorySettings
        fields = ["costing_method", "allow_negative_stock", "auto_generate_sku", "sku_prefix", "sku_next_number",
                  "default_low_stock_threshold", "default_warehouse", "default_warehouse_name", "default_unit",
                  "default_unit_name", "default_identification_standard_id", "default_identification_standard_name",
                  "initialized_at", "updated_at"]
        read_only_fields = ["costing_method", "sku_next_number", "initialized_at", "updated_at", "default_identification_standard_name"]

    def get_default_unit_name(self, obj) -> str:
        return (obj.default_unit.alias or obj.default_unit.name) if obj.default_unit_id else ""

    def validate_sku_prefix(self, value):
        value = value.strip().upper()
        if not re.fullmatch(r"[A-Z0-9]{2,10}", value):
            raise serializers.ValidationError("El prefijo debe tener de 2 a 10 letras o números.")
        return value

    def validate_default_low_stock_threshold(self, value):
        if value < 0:
            raise serializers.ValidationError("El umbral no puede ser negativo.")
        return value

    def validate_default_warehouse(self, value):
        if value is not None:
            self._own(value, "El almacén no es válido.")
            if not value.is_active:
                raise serializers.ValidationError("El almacén predeterminado debe estar activo.")
        return value

    def validate_default_unit(self, value):
        if value is not None:
            self._own(value, "La unidad de medida no es válida.")
            if not value.is_active:
                raise serializers.ValidationError("La unidad predeterminada debe estar activa.")
        return value

    def validate(self, attrs):
        standard_id = attrs.get("default_identification_standard_id")
        if standard_id:
            catalog = catalogs.fetch_inventory_catalogs(self.context.get("environment", "sandbox")).get("type_item_identifications") or []
            match = next((i for i in catalog if catalogs.identification_identity(i)[0] == str(standard_id)), None)
            if match is None:
                raise serializers.ValidationError({"default_identification_standard_id": "El estándar no existe en el catálogo oficial de MATIAS."})
            if match is not None:
                attrs["default_identification_standard_name"] = catalogs.identification_identity(match)[1]
        elif "default_identification_standard_id" in attrs:
            attrs["default_identification_standard_name"] = ""
        return attrs
