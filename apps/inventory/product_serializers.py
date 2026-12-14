"""Serializadores de productos, variantes, precios, imágenes y política de stock."""
from decimal import Decimal

from rest_framework import serializers

from apps.media import services as media_services

from . import product_domain, product_services
from .models import (
    InventoryUnit,
    Product,
    ProductAttribute,
    ProductAttributeValue,
    ProductBrand,
    ProductCategory,
    ProductImage,
    ProductPriceHistory,
    ProductStockPolicy,
    ProductTax,
    ProductVariant,
    ProductVariantAttributeValue,
    StorageLocation,
    Warehouse,
)


def _money(value):
    if value is None:
        return None
    return f"{Decimal(value):.4f}"


class VariantAttributeValueSerializer(serializers.ModelSerializer):
    id = serializers.IntegerField(source="value_id")
    label = serializers.CharField(source="value.value")
    attribute = serializers.IntegerField(source="attribute_id")
    attribute_name = serializers.CharField(source="attribute.name")
    attribute_code = serializers.CharField(source="attribute.code")
    color_hex = serializers.CharField(source="value.color_hex")

    class Meta:
        model = ProductVariantAttributeValue
        fields = ["id", "label", "attribute", "attribute_name", "attribute_code", "color_hex"]


class ProductTaxSerializer(serializers.ModelSerializer):
    rate = serializers.DecimalField(max_digits=7, decimal_places=4, read_only=True)
    fixed_amount = serializers.DecimalField(max_digits=18, decimal_places=4, read_only=True)

    class Meta:
        model = ProductTax
        fields = ["id", "tax_id", "code", "name", "rate", "fixed_amount"]


class ProductImageSerializer(serializers.ModelSerializer):
    """Metadatos de imagen y URLs firmadas directas (cuando el CDN está configurado)."""

    variants = serializers.SerializerMethodField()
    urls = serializers.SerializerMethodField()

    class Meta:
        model = ProductImage
        fields = ["id", "alt_text", "is_primary", "position", "width", "height", "variants", "urls"]

    def get_variants(self, obj) -> dict:
        if not obj.asset_id:
            return {}
        return {
            name: {
                "width": data.get("width"),
                "height": data.get("height"),
                "size": data.get("size"),
            }
            for name, data in (obj.asset.variants or {}).items()
        }

    def get_urls(self, obj) -> dict:
        if not obj.asset_id:
            return {}
        return media_services.signed_variant_urls(obj.asset)


class ProductStockPolicySerializer(serializers.ModelSerializer):
    preferred_warehouse_name = serializers.CharField(
        source="preferred_warehouse.name", read_only=True, default=""
    )
    preferred_location_name = serializers.CharField(
        source="preferred_location.name", read_only=True, default=""
    )

    class Meta:
        model = ProductStockPolicy
        fields = [
            "id", "min_stock", "max_stock", "reorder_point",
            "preferred_warehouse", "preferred_warehouse_name",
            "preferred_location", "preferred_location_name",
            "control_lots", "control_serial_numbers", "control_expiry",
        ]


class VariantSerializer(serializers.ModelSerializer):
    attribute_values = VariantAttributeValueSerializer(many=True, read_only=True)
    cost = serializers.SerializerMethodField()
    base_price = serializers.SerializerMethodField()
    final_price = serializers.SerializerMethodField()
    tax_amount = serializers.SerializerMethodField()
    margin_percent = serializers.SerializerMethodField()
    markup_percent = serializers.SerializerMethodField()

    class Meta:
        model = ProductVariant
        fields = [
            "id", "sku", "barcode", "is_default", "attribute_values",
            "cost", "base_price", "final_price", "tax_amount",
            "margin_percent", "markup_percent", "price_mode",
            "price_includes_tax", "is_active", "position",
        ]

    @property
    def _show_costs(self):
        return bool(self.context.get("show_costs", True))

    def get_cost(self, obj) -> str | None:
        return _money(obj.cost) if self._show_costs else None

    def get_base_price(self, obj) -> str | None:
        return _money(obj.base_price)

    def get_final_price(self, obj) -> str | None:
        return _money(obj.final_price)

    def get_tax_amount(self, obj) -> str | None:
        return _money(obj.tax_amount)

    def get_margin_percent(self, obj) -> str | None:
        return _money(obj.margin_percent) if self._show_costs else None

    def get_markup_percent(self, obj) -> str | None:
        return _money(obj.markup_percent) if self._show_costs else None


class ProductAttributeUsageReadSerializer(serializers.Serializer):
    id = serializers.IntegerField(source="attribute.id")
    name = serializers.CharField(source="attribute.name")
    code = serializers.CharField(source="attribute.code")
    attribute_type = serializers.CharField(source="attribute.attribute_type")
    values = serializers.SerializerMethodField()

    def get_values(self, obj) -> list[dict]:
        return [
            {
                "id": value.id,
                "label": value.value,
                "color_hex": value.color_hex,
                "sort_order": value.sort_order,
            }
            for value in obj.attribute.values.filter(is_active=True).order_by("sort_order", "value")
        ]


class ProductListSerializer(serializers.ModelSerializer):
    sku = serializers.SerializerMethodField()
    category_name = serializers.CharField(source="category.name", read_only=True, default="")
    brand_name = serializers.CharField(source="brand.name", read_only=True, default="")
    unit_name = serializers.SerializerMethodField()
    has_variants = serializers.SerializerMethodField()
    variant_count = serializers.SerializerMethodField()
    cost = serializers.SerializerMethodField()
    base_price = serializers.SerializerMethodField()
    final_price = serializers.SerializerMethodField()
    margin_percent = serializers.SerializerMethodField()
    primary_image_id = serializers.SerializerMethodField()
    primary_image_urls = serializers.SerializerMethodField()
    total_stock = serializers.SerializerMethodField()

    class Meta:
        model = Product
        fields = [
            "id", "name", "sku", "category_name", "brand_name", "unit_name",
            "product_type", "has_variants", "variant_count", "total_stock", "cost", "base_price",
            "final_price", "margin_percent", "is_active", "primary_image_id", "updated_at",
            "primary_image_urls",
        ]

    def _variants(self, obj):
        return list(obj.variants.all())

    def _primary_variant(self, obj):
        variants = self._variants(obj)
        for variant in variants:
            if variant.is_default:
                return variant
        return variants[0] if variants else None

    @property
    def _show_costs(self):
        return bool(self.context.get("show_costs", True))

    def get_sku(self, obj) -> str:
        variant = self._primary_variant(obj)
        return variant.sku if variant else ""

    def get_unit_name(self, obj) -> str:
        if not obj.unit_id:
            return ""
        return obj.unit.alias or obj.unit.name

    def get_has_variants(self, obj) -> bool:
        return obj.product_type == Product.TYPE_VARIANT

    def get_variant_count(self, obj) -> int:
        annotated = getattr(obj, "variant_count_annotated", None)
        return annotated if annotated is not None else len(self._variants(obj))

    def get_cost(self, obj) -> str | None:
        variant = self._primary_variant(obj)
        return _money(variant.cost) if variant and self._show_costs else None

    def get_base_price(self, obj) -> str | None:
        variant = self._primary_variant(obj)
        return _money(variant.base_price) if variant else None

    def get_final_price(self, obj) -> str | None:
        variant = self._primary_variant(obj)
        return _money(variant.final_price) if variant else None

    def get_margin_percent(self, obj) -> str | None:
        variant = self._primary_variant(obj)
        return _money(variant.margin_percent) if variant and self._show_costs else None

    def get_primary_image_id(self, obj) -> int | None:
        annotated = getattr(obj, "primary_image_annotated", None)
        if annotated is not None:
            return annotated
        cached = getattr(obj, "_prefetched_objects_cache", {}).get("images")
        if cached is not None:
            for image in cached:
                if image.is_primary:
                    return image.pk
            return None
        return obj.images.filter(is_primary=True).values_list("pk", flat=True).first()

    def get_primary_image_urls(self, obj) -> dict:
        prefetched = getattr(obj, "_primary_images", None)
        image = (
            prefetched[0]
            if prefetched
            else obj.images.filter(is_primary=True).select_related("asset").first()
        )
        if not image or not image.asset_id:
            return {}
        return media_services.signed_variant_urls(image.asset, {"thumbnail"})

    def get_total_stock(self, obj) -> str:
        return format(getattr(obj, "total_stock_annotated", 0) or 0, ".3f")


class ProductDetailSerializer(serializers.ModelSerializer):
    category_name = serializers.CharField(source="category.name", read_only=True, default="")
    brand_name = serializers.CharField(source="brand.name", read_only=True, default="")
    unit_name = serializers.SerializerMethodField()
    attributes = ProductAttributeUsageReadSerializer(source="attribute_usages", many=True, read_only=True)
    taxes = ProductTaxSerializer(many=True, read_only=True)
    variants = VariantSerializer(many=True, read_only=True)
    images = ProductImageSerializer(many=True, read_only=True)
    stock_policy = ProductStockPolicySerializer(read_only=True)
    sku = serializers.SerializerMethodField()
    variant_count = serializers.SerializerMethodField()
    has_variants = serializers.SerializerMethodField()
    primary_image_id = serializers.SerializerMethodField()
    price_summary = serializers.SerializerMethodField()
    total_stock = serializers.SerializerMethodField()

    class Meta:
        model = Product
        fields = [
            "id", "name", "description", "commercial_reference", "model_name",
            "category", "category_name", "brand", "brand_name", "unit", "unit_name",
            "identification_standard_id", "identification_standard_name", "product_type",
            "tax_behavior", "is_active", "sku", "variant_count", "has_variants", "total_stock",
            "attributes", "taxes", "variants", "images", "stock_policy",
            "primary_image_id", "price_summary", "created_at", "updated_at",
        ]

    def get_unit_name(self, obj) -> str:
        if not obj.unit_id:
            return ""
        return obj.unit.alias or obj.unit.name

    def get_sku(self, obj) -> str:
        variants = list(obj.variants.all())
        for variant in variants:
            if variant.is_default:
                return variant.sku
        return variants[0].sku if variants else ""

    def get_variant_count(self, obj) -> int:
        return len(list(obj.variants.all()))

    def get_has_variants(self, obj) -> bool:
        return obj.product_type == Product.TYPE_VARIANT

    def get_primary_image_id(self, obj) -> int | None:
        for image in obj.images.all():
            if image.is_primary:
                return image.pk
        return None

    def get_total_stock(self, obj) -> str:
        return format(getattr(obj, "total_stock_annotated", 0) or 0, ".3f")

    def get_price_summary(self, obj) -> dict:
        summary = product_services.ProductQ.price_summary(obj)
        return {
            "variant_count": summary["variant_count"],
            "min_base_price": _money(summary["min_base_price"]) if summary["min_base_price"] is not None else None,
            "max_base_price": _money(summary["max_base_price"]) if summary["max_base_price"] is not None else None,
            "min_final_price": _money(summary["min_final_price"]) if summary["min_final_price"] is not None else None,
            "max_final_price": _money(summary["max_final_price"]) if summary["max_final_price"] is not None else None,
            "has_prices": summary["has_prices"],
        }


class PriceHistorySerializer(serializers.ModelSerializer):
    sku = serializers.CharField(source="variant.sku", read_only=True)
    cost = serializers.SerializerMethodField()
    margin_percent = serializers.SerializerMethodField()
    markup_percent = serializers.SerializerMethodField()

    class Meta:
        model = ProductPriceHistory
        fields = [
            "id", "variant", "sku", "cost", "base_price", "final_price", "tax_amount",
            "margin_percent", "markup_percent", "price_mode", "taxes_snapshot", "reason",
            "created_at",
        ]
        extra_kwargs = {
            "base_price": {"read_only": True},
            "final_price": {"read_only": True},
            "tax_amount": {"read_only": True},
            "price_mode": {"read_only": True},
        }

    @property
    def _show_costs(self):
        return bool(self.context.get("show_costs", True))

    def get_cost(self, obj) -> str | None:
        return _money(obj.cost) if self._show_costs else None

    def get_margin_percent(self, obj) -> str | None:
        return _money(obj.margin_percent) if self._show_costs else None

    def get_markup_percent(self, obj) -> str | None:
        return _money(obj.markup_percent) if self._show_costs else None


# ------------------------------------------------------------------ input payloads
class AttributeEntrySerializer(serializers.Serializer):
    attribute = serializers.IntegerField()
    values = serializers.ListField(child=serializers.IntegerField(), allow_empty=False)


class TaxEntrySerializer(serializers.Serializer):
    tax_id = serializers.CharField(max_length=50)
    code = serializers.CharField(max_length=20, required=False, allow_blank=True, default="")
    name = serializers.CharField(max_length=120, required=False, allow_blank=True, default="")
    rate = serializers.DecimalField(
        max_digits=7, decimal_places=4, min_value=Decimal("0"), default=Decimal("0")
    )
    fixed_amount = serializers.DecimalField(
        max_digits=18, decimal_places=4, min_value=Decimal("0"), default=Decimal("0")
    )


class VariantEntrySerializer(serializers.Serializer):
    id = serializers.IntegerField(required=False, allow_null=True)
    sku = serializers.CharField(max_length=60, required=False, allow_blank=True)
    barcode = serializers.CharField(max_length=64, required=False, allow_blank=True)
    attribute_value_ids = serializers.ListField(
        child=serializers.IntegerField(), required=False, allow_empty=True
    )
    cost = serializers.DecimalField(
        max_digits=18, decimal_places=4, min_value=Decimal("0"), default=Decimal("0")
    )
    price_mode = serializers.ChoiceField(
        choices=[choice[0] for choice in ProductVariant.PRICE_MODE_CHOICES],
        default=ProductVariant.MODE_DIRECT,
    )
    price_value = serializers.DecimalField(
        max_digits=18, decimal_places=4, min_value=Decimal("0"), default=Decimal("0")
    )
    price_includes_tax = serializers.BooleanField(default=False)
    is_active = serializers.BooleanField(default=True)

    def validate_sku(self, value):
        normalized = product_domain.normalize_sku(value)
        if normalized and not product_domain.is_valid_sku(normalized):
            raise serializers.ValidationError(
                "El SKU debe empezar por letra o número y solo admite A-Z, 0-9, punto, guion y guion bajo (máximo 60)."
            )
        return normalized

    def validate_barcode(self, value):
        normalized = product_domain.normalize_barcode(value)
        if normalized and not product_domain.is_valid_barcode(normalized):
            raise serializers.ValidationError(
                "El código de barras debe tener entre 4 y 64 caracteres A-Z, a-z, 0-9, punto, guion o guion bajo."
            )
        return normalized

    def validate_attribute_value_ids(self, values):
        if len(values) != len(set(values)):
            raise serializers.ValidationError("No puedes repetir un valor de atributo en la misma variante.")
        return values

    def validate(self, attrs):
        if attrs.get("price_mode") == ProductVariant.MODE_MARGIN and attrs.get("price_value", 0) >= 100:
            raise serializers.ValidationError({"price_value": "El margen debe ser menor que 100%."})
        return attrs


class StockPolicyEntrySerializer(serializers.Serializer):
    min_stock = serializers.DecimalField(
        max_digits=18, decimal_places=3, min_value=Decimal("0"), default=Decimal("0")
    )
    max_stock = serializers.DecimalField(
        max_digits=18, decimal_places=3, min_value=Decimal("0"), required=False, allow_null=True
    )
    reorder_point = serializers.DecimalField(
        max_digits=18, decimal_places=3, min_value=Decimal("0"), required=False, allow_null=True
    )
    preferred_warehouse = serializers.IntegerField(required=False, allow_null=True)
    preferred_location = serializers.IntegerField(required=False, allow_null=True)
    control_lots = serializers.BooleanField(default=False)
    control_serial_numbers = serializers.BooleanField(default=False)
    control_expiry = serializers.BooleanField(default=False)

    def validate(self, attrs):
        for field in ("control_lots", "control_serial_numbers", "control_expiry"):
            if attrs.get(field):
                raise serializers.ValidationError(
                    {field: "El control por lotes, series y vencimientos estará disponible en una fase posterior."}
                )
        maximum = attrs.get("max_stock")
        if maximum is not None and attrs.get("min_stock") is not None and attrs["min_stock"] > maximum:
            raise serializers.ValidationError(
                {"max_stock": "El stock máximo no puede ser menor que el mínimo."}
            )
        return attrs


class ProductImageUploadSerializer(serializers.Serializer):
    image = serializers.ImageField()
    alt_text = serializers.CharField(max_length=160, required=False, allow_blank=True, default="")
    is_primary = serializers.BooleanField(required=False, default=False)


class ProductWriteSerializer(serializers.Serializer):
    """Entrada de creación/actualización. La semántica final la aplica el servicio."""

    name = serializers.CharField(max_length=200)
    description = serializers.CharField(required=False, allow_blank=True, default="")
    commercial_reference = serializers.CharField(
        max_length=80, required=False, allow_blank=True, default=""
    )
    model_name = serializers.CharField(max_length=120, required=False, allow_blank=True, default="")
    category = serializers.IntegerField(required=False, allow_null=True)
    brand = serializers.IntegerField(required=False, allow_null=True)
    unit = serializers.IntegerField(required=False, allow_null=True)
    identification_standard_id = serializers.CharField(
        max_length=50, required=False, allow_blank=True, default=""
    )
    product_type = serializers.ChoiceField(
        choices=Product.TYPE_CHOICES, default=Product.TYPE_SIMPLE
    )
    tax_behavior = serializers.ChoiceField(
        choices=Product.TAX_BEHAVIOR_CHOICES, default=Product.TAX_TAXED
    )
    attributes = AttributeEntrySerializer(many=True, required=False)
    taxes = TaxEntrySerializer(many=True, required=False)
    variants = VariantEntrySerializer(many=True, required=False)
    stock_policy = StockPolicyEntrySerializer(required=False, allow_null=True)
    initial_stock = serializers.IntegerField(
        required=False, allow_null=True, min_value=0
    )

    @property
    def company(self):
        return self.context["company"]

    def validate_name(self, value):
        value = value.strip()
        if len(value) < 2:
            raise serializers.ValidationError("El nombre debe tener al menos 2 caracteres.")
        return value

    def _owned(self, model, pk, field, label):
        obj = model.objects.filter(pk=pk, company=self.company).first()
        if obj is None:
            raise serializers.ValidationError({field: f"{label} no existe en la empresa."})
        return obj

    def validate_category(self, value):
        if value is None:
            return None
        category = self._owned(ProductCategory, value, "category", "La categoría")
        if not category.is_active:
            raise serializers.ValidationError("La categoría debe estar activa.")
        return category

    def validate_brand(self, value):
        if value is None:
            return None
        brand = self._owned(ProductBrand, value, "brand", "La marca")
        if not brand.is_active:
            raise serializers.ValidationError("La marca debe estar activa.")
        return brand

    def validate_unit(self, value):
        if value is None:
            return None
        unit = self._owned(InventoryUnit, value, "unit", "La unidad de medida")
        if not unit.is_active:
            raise serializers.ValidationError("La unidad de medida debe estar activa.")
        return unit

    def validate_attributes(self, entries):
        seen_attributes, prepared = set(), []
        for entry in entries:
            attribute = self._owned(
                ProductAttribute, entry["attribute"], "attributes", "El atributo"
            )
            if not attribute.is_active:
                raise serializers.ValidationError({"attributes": f"El atributo «{attribute.name}» está inactivo."})
            if attribute.pk in seen_attributes:
                raise serializers.ValidationError({"attributes": f"El atributo «{attribute.name}» está repetido."})
            seen_attributes.add(attribute.pk)
            values = list(
                ProductAttributeValue.objects.filter(
                    pk__in=entry["values"], attribute=attribute
                ).order_by("sort_order", "id")
            )
            if len(values) != len(set(entry["values"])):
                raise serializers.ValidationError(
                    {"attributes": f"Algún valor no pertenece al atributo «{attribute.name}»."}
                )
            if any(not value.is_active for value in values):
                raise serializers.ValidationError({"attributes": "No puedes usar valores de atributo inactivos."})
            prepared.append({"attribute": attribute, "values": values})
        return prepared

    def validate_taxes(self, entries):
        seen = set()
        for entry in entries:
            if entry["tax_id"] in seen:
                raise serializers.ValidationError({"taxes": f"El impuesto {entry['tax_id']} está repetido."})
            seen.add(entry["tax_id"])
        return entries

    def validate_variants(self, entries):
        seen_ids, prepared = set(), []
        for entry in entries:
            variant_id = entry.get("id")
            if variant_id:
                if variant_id in seen_ids:
                    raise serializers.ValidationError({"variants": "No puedes repetir una variante."})
                seen_ids.add(variant_id)
            value_ids = entry.get("attribute_value_ids") or []
            values = list(
                ProductAttributeValue.objects.filter(pk__in=value_ids)
                .select_related("attribute")
                .order_by("attribute_id", "sort_order", "id")
            )
            if len(values) != len(set(value_ids)):
                raise serializers.ValidationError({"variants": "Algún valor de atributo no existe."})
            for value in values:
                if value.attribute.company_id != self.company.pk:
                    raise serializers.ValidationError(
                        {"variants": "Un valor de atributo pertenece a otra empresa."}
                    )
                if not value.is_active:
                    raise serializers.ValidationError({"variants": "No puedes usar valores de atributo inactivos."})
            prepared.append({**entry, "attribute_values": values})
        return prepared

    def validate_stock_policy(self, value):
        if value is None:
            return None
        warehouse = None
        if value.get("preferred_warehouse"):
            warehouse = self._owned(
                Warehouse, value["preferred_warehouse"], "preferred_warehouse", "El almacén"
            )
            if not warehouse.is_active:
                raise serializers.ValidationError({"preferred_warehouse": "El almacén debe estar activo."})
        location = None
        if value.get("preferred_location"):
            location = self._owned(
                StorageLocation, value["preferred_location"], "preferred_location", "La ubicación"
            )
            if not location.is_active:
                raise serializers.ValidationError({"preferred_location": "La ubicación debe estar activa."})
            if warehouse is not None and location.warehouse_id != warehouse.pk:
                raise serializers.ValidationError(
                    {"preferred_location": "La ubicación no pertenece al almacén seleccionado."}
                )
            if warehouse is None:
                warehouse = location.warehouse
        return {
            "min_stock": value.get("min_stock", Decimal("0")),
            "max_stock": value.get("max_stock"),
            "reorder_point": value.get("reorder_point"),
            "preferred_warehouse": warehouse,
            "preferred_location": location,
        }

    def validate(self, attrs):
        instance = self.instance
        product_type = attrs.get(
            "product_type", instance.product_type if instance else Product.TYPE_SIMPLE
        )
        tax_behavior = attrs.get(
            "tax_behavior", instance.tax_behavior if instance else Product.TAX_TAXED
        )
        taxes = attrs.get("taxes")
        if tax_behavior != Product.TAX_TAXED and taxes:
            raise serializers.ValidationError(
                {"taxes": "Un producto exento o excluido no puede tener impuestos configurados."}
            )
        attributes = attrs.get("attributes")
        if product_type == Product.TYPE_SIMPLE:
            if attributes:
                raise serializers.ValidationError(
                    {"attributes": "Un producto simple no puede declarar atributos de variante."}
                )
            if attrs.get("variants") and len(attrs["variants"]) > 1:
                raise serializers.ValidationError({"variants": "Un producto simple admite una sola variante."})
        else:
            if attributes is not None and not attributes:
                raise serializers.ValidationError({"attributes": "Declara al menos un atributo con valores."})
            if "variants" in attrs and not attrs["variants"]:
                raise serializers.ValidationError({"variants": "Un producto con variantes requiere al menos una variante."})
        if instance is not None and "product_type" in attrs and attrs["product_type"] != instance.product_type:
            raise serializers.ValidationError(
                {"product_type": "No puedes cambiar el tipo de un producto existente; crea uno nuevo."}
            )
        if instance is None and (attrs.get("initial_stock") or 0) > 0:
            policy = attrs.get("stock_policy") or {}
            if not policy.get("preferred_location"):
                raise serializers.ValidationError(
                    {
                        "preferred_location": (
                            "Selecciona un almacén y una ubicación preferida para registrar el stock inicial."
                        )
                    }
                )
        return attrs


__all__ = [
    "ProductWriteSerializer",
    "ProductListSerializer",
    "ProductDetailSerializer",
    "ProductImageUploadSerializer",
    "ProductImageSerializer",
    "ProductTaxSerializer",
    "ProductStockPolicySerializer",
    "VariantSerializer",
    "PriceHistorySerializer",
]
