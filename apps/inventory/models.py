from decimal import Decimal
from pathlib import Path
import uuid

from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import Q
from django.db.models.functions import Lower
from django.db.models.signals import post_delete
from django.dispatch import receiver

from . import domain, product_domain


class TenantOwnedModel(models.Model):
    """Cada registro pertenece a una sola empresa."""

    company = models.ForeignKey("companies.Company", on_delete=models.PROTECT, related_name="+")
    created_by = models.ForeignKey("accounts.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True

    def clean(self):
        super().clean()
        # La desactivación tiene las mismas reglas por cualquier vía de escritura,
        # no solo a través del endpoint toggle-active.
        if self.pk and not getattr(self, "is_active", True):
            previously_active = (
                type(self).objects.filter(pk=self.pk).values_list("is_active", flat=True).first()
            )
            if previously_active:
                blocker = self.deactivation_blocker()
                if blocker:
                    raise ValidationError({"is_active": blocker})

    def save(self, *args, **kwargs):
        # La integridad multiempresa no depende del serializador: cualquier escritura
        # con save() (API, admin, scripts o futuros módulos) valida las invariantes.
        self.clean()
        return super().save(*args, **kwargs)

    # Hooks de integridad: devuelven un mensaje si la operación debe bloquearse.
    def deactivation_blocker(self):
        return None

    def activation_blocker(self):
        return None


class ProductCategory(TenantOwnedModel):
    MAX_DEPTH = 5

    parent = models.ForeignKey("self", on_delete=models.PROTECT, null=True, blank=True, related_name="children")
    name = models.CharField(max_length=120)
    code = models.CharField(max_length=40, blank=True, default="")
    description = models.CharField(max_length=255, blank=True, default="")
    sort_order = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)

    class Meta:
        db_table = "inventory_product_category"
        ordering = ["sort_order", "name"]
        indexes = [models.Index(fields=["company", "is_active"], name="inv_cat_company_active_idx")]
        constraints = [
            models.UniqueConstraint(Lower("name"), "company", "parent", condition=Q(parent__isnull=False), name="inv_cat_name_parent_ci"),
            models.UniqueConstraint(Lower("name"), "company", condition=Q(parent__isnull=True), name="inv_cat_name_root_ci"),
        ]

    def __str__(self):
        return self.name

    def clean(self):
        super().clean()
        domain.validate_category(self, self.parent)

    def deactivation_blocker(self):
        if self.children.filter(is_active=True).exists():
            return "Desactiva primero las subcategorías activas de esta categoría."
        if self.products.filter(is_active=True).exists():
            return "No puedes desactivar una categoría con productos activos."
        return None

    def activation_blocker(self):
        if self.parent_id and not self.parent.is_active:
            return "Activa primero la categoría padre."
        return None


class ProductBrand(TenantOwnedModel):
    name = models.CharField(max_length=120)
    description = models.CharField(max_length=255, blank=True, default="")
    is_active = models.BooleanField(default=True)

    class Meta:
        db_table = "inventory_product_brand"
        ordering = ["name"]
        indexes = [models.Index(fields=["company", "is_active"], name="inv_brand_company_active_idx")]
        constraints = [models.UniqueConstraint(Lower("name"), "company", name="inv_brand_name_ci")]

    def __str__(self):
        return self.name

    def deactivation_blocker(self):
        if self.products.filter(is_active=True).exists():
            return "No puedes desactivar una marca con productos activos."
        return None


class Warehouse(TenantOwnedModel):
    TYPE_WAREHOUSE = "warehouse"
    TYPE_STORE = "store"
    TYPE_DISTRIBUTION = "distribution"
    TYPE_CHOICES = [
        (TYPE_WAREHOUSE, "Bodega"),
        (TYPE_STORE, "Tienda"),
        (TYPE_DISTRIBUTION, "Centro de distribución"),
    ]

    code = models.CharField(max_length=30)
    name = models.CharField(max_length=120)
    warehouse_type = models.CharField(max_length=20, choices=TYPE_CHOICES, default=TYPE_WAREHOUSE)
    address = models.CharField(max_length=255, blank=True, default="")
    city_name = models.CharField(max_length=120, blank=True, default="")
    phone = models.CharField(max_length=50, blank=True, default="")
    manager_name = models.CharField(max_length=120, blank=True, default="")
    is_default = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)

    class Meta:
        db_table = "inventory_warehouse"
        ordering = ["-is_default", "name"]
        indexes = [models.Index(fields=["company", "is_active"], name="inv_wh_company_active_idx")]
        constraints = [
            models.UniqueConstraint(fields=["company", "code"], name="inv_unique_wh_code_company"),
            models.UniqueConstraint(fields=["company"], condition=Q(is_default=True), name="inv_one_default_warehouse"),
        ]

    def __str__(self):
        return f"{self.code} · {self.name}"

    def clean(self):
        super().clean()
        domain.validate_warehouse(self)

    def deactivation_blocker(self):
        if self.is_default:
            return "No puedes desactivar el almacén predeterminado. Define otro como predeterminado primero."
        if self.locations.filter(is_active=True).exists():
            return "Desactiva primero las ubicaciones activas del almacén."
        return None


class StorageLocation(TenantOwnedModel):
    MAX_DEPTH = 6
    TYPE_ZONE = "zone"
    TYPE_AISLE = "aisle"
    TYPE_SHELF = "shelf"
    TYPE_POSITION = "position"
    TYPE_DISPLAY = "display"
    TYPE_STORAGE = "storage"
    TYPE_OTHER = "other"
    TYPE_CHOICES = [
        (TYPE_ZONE, "Zona"),
        (TYPE_AISLE, "Pasillo"),
        (TYPE_SHELF, "Estantería"),
        (TYPE_POSITION, "Posición"),
        (TYPE_DISPLAY, "Exhibición"),
        (TYPE_STORAGE, "Almacenamiento"),
        (TYPE_OTHER, "Otra"),
    ]

    warehouse = models.ForeignKey(Warehouse, on_delete=models.PROTECT, related_name="locations")
    parent = models.ForeignKey("self", on_delete=models.PROTECT, null=True, blank=True, related_name="children")
    code = models.CharField(max_length=40)
    name = models.CharField(max_length=120)
    location_type = models.CharField(max_length=20, choices=TYPE_CHOICES, default=TYPE_STORAGE)
    is_sellable = models.BooleanField(default=True)
    is_default = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)

    class Meta:
        db_table = "inventory_storage_location"
        ordering = ["warehouse_id", "-is_default", "code"]
        indexes = [models.Index(fields=["company", "warehouse", "is_active"], name="inv_loc_company_wh_idx")]
        constraints = [
            models.UniqueConstraint(fields=["warehouse", "code"], name="inv_unique_location_code_per_warehouse"),
            models.UniqueConstraint(fields=["warehouse"], condition=Q(is_default=True), name="inv_one_default_location"),
        ]

    def __str__(self):
        return f"{self.warehouse.code}/{self.code}"

    def clean(self):
        super().clean()
        domain.validate_location(
            self,
            warehouse=self.warehouse if self.warehouse_id else None,
            parent=self.parent if self.parent_id else None,
        )

    def deactivation_blocker(self):
        if self.is_default:
            return "No puedes desactivar la ubicación predeterminada del almacén."
        if self.children.filter(is_active=True).exists():
            return "Desactiva primero las sububicaciones activas."
        return None

    def activation_blocker(self):
        if not self.warehouse.is_active:
            return "Activa primero el almacén."
        if self.parent_id and not self.parent.is_active:
            return "Activa primero la ubicación padre."
        return None


class ProductAttribute(TenantOwnedModel):
    TYPE_SELECT = "select"
    TYPE_COLOR = "color"
    TYPE_SIZE = "size"
    TYPE_TEXT = "text"
    TYPE_CHOICES = [
        (TYPE_SELECT, "Lista de opciones"),
        (TYPE_COLOR, "Color"),
        (TYPE_SIZE, "Talla o tamaño"),
        (TYPE_TEXT, "Texto libre"),
    ]

    name = models.CharField(max_length=80)
    code = models.SlugField(max_length=60)
    attribute_type = models.CharField(max_length=20, choices=TYPE_CHOICES, default=TYPE_SELECT)
    is_active = models.BooleanField(default=True)

    class Meta:
        db_table = "inventory_product_attribute"
        ordering = ["name"]
        constraints = [models.UniqueConstraint(fields=["company", "code"], name="inv_unique_attr_code_company")]

    def __str__(self):
        return self.name

    def deactivation_blocker(self):
        if self.attribute_usages.filter(product__is_active=True).exists():
            return "No puedes desactivar un atributo usado por productos activos."
        return None


class ProductAttributeValue(models.Model):
    attribute = models.ForeignKey(ProductAttribute, on_delete=models.CASCADE, related_name="values")
    value = models.CharField(max_length=80)
    color_hex = models.CharField(max_length=9, blank=True, default="")
    sort_order = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)

    class Meta:
        db_table = "inventory_product_attribute_value"
        ordering = ["sort_order", "value"]
        constraints = [models.UniqueConstraint(fields=["attribute", "value"], name="inv_unique_attribute_value")]

    def __str__(self):
        return f"{self.attribute.name}: {self.value}"


class InventoryUnit(TenantOwnedModel):
    """Unidad de medida habilitada por la empresa a partir del catálogo `quantity-units` de MATIAS."""

    matias_unit_id = models.CharField(max_length=50)
    code = models.CharField(max_length=30, blank=True, default="")
    name = models.CharField(max_length=160)
    alias = models.CharField(max_length=80, blank=True, default="")
    quantity_precision = models.PositiveSmallIntegerField(default=3)
    is_default = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)

    class Meta:
        db_table = "inventory_unit"
        ordering = ["-is_default", "name"]
        constraints = [
            models.UniqueConstraint(fields=["company", "matias_unit_id"], name="inv_unique_unit_company"),
            models.UniqueConstraint(fields=["company"], condition=Q(is_default=True), name="inv_one_default_unit"),
        ]

    def __str__(self):
        return self.alias or self.name

    def clean(self):
        super().clean()
        domain.validate_unit(self)
        if self.quantity_precision > 3:
            raise ValidationError({"quantity_precision": "La precisión debe estar entre 0 y 3."})

    def deactivation_blocker(self):
        if self.is_default:
            return "No puedes desactivar la unidad de medida predeterminada."
        if self.products.filter(is_active=True).exists():
            return "No puedes desactivar una unidad usada por productos activos."
        return None


class InventorySettings(models.Model):
    COSTING_WEIGHTED_AVERAGE = "weighted_average"
    COSTING_CHOICES = [(COSTING_WEIGHTED_AVERAGE, "Costo promedio ponderado móvil")]

    company = models.OneToOneField("companies.Company", on_delete=models.PROTECT, related_name="inventory_settings")
    costing_method = models.CharField(max_length=30, choices=COSTING_CHOICES, default=COSTING_WEIGHTED_AVERAGE)
    allow_negative_stock = models.BooleanField(default=False)
    auto_generate_sku = models.BooleanField(default=True)
    sku_prefix = models.CharField(max_length=10, default="PRD")
    sku_next_number = models.PositiveIntegerField(default=1)
    default_low_stock_threshold = models.DecimalField(max_digits=14, decimal_places=3, default=Decimal("5.000"))
    default_warehouse = models.ForeignKey(Warehouse, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    default_unit = models.ForeignKey(InventoryUnit, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    default_identification_standard_id = models.CharField(max_length=50, blank=True, default="")
    default_identification_standard_name = models.CharField(max_length=160, blank=True, default="")
    initialized_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "inventory_settings"

    def __str__(self):
        return f"Preferencias de inventario · empresa {self.company_id}"

    def save(self, *args, **kwargs):
        self.clean()
        return super().save(*args, **kwargs)

    def clean(self):
        super().clean()
        domain.validate_settings_defaults(self)


def product_image_upload(instance, filename):
    suffix = Path(filename).suffix.lower() or ".bin"
    return f"products/{instance.company_id}/{instance.product_id}/{uuid.uuid4().hex}{suffix}"


class Product(TenantOwnedModel):
    TYPE_SIMPLE = "simple"
    TYPE_VARIANT = "variant"
    TYPE_CHOICES = [(TYPE_SIMPLE, "Simple"), (TYPE_VARIANT, "Con variantes")]

    TAX_TAXED = "taxed"
    TAX_EXEMPT = "exempt"
    TAX_EXCLUDED = "excluded"
    TAX_BEHAVIOR_CHOICES = [
        (TAX_TAXED, "Gravado"),
        (TAX_EXEMPT, "Exento"),
        (TAX_EXCLUDED, "Excluido"),
    ]

    name = models.CharField(max_length=200)
    description = models.TextField(blank=True, default="")
    commercial_reference = models.CharField(max_length=80, blank=True, default="")
    model_name = models.CharField(max_length=120, blank=True, default="")
    category = models.ForeignKey(
        ProductCategory, on_delete=models.PROTECT, null=True, blank=True, related_name="products"
    )
    brand = models.ForeignKey(ProductBrand, on_delete=models.PROTECT, null=True, blank=True, related_name="products")
    unit = models.ForeignKey(
        InventoryUnit, on_delete=models.PROTECT, null=True, blank=True, related_name="products"
    )
    identification_standard_id = models.CharField(max_length=50, blank=True, default="")
    identification_standard_name = models.CharField(max_length=160, blank=True, default="")
    product_type = models.CharField(max_length=20, choices=TYPE_CHOICES, default=TYPE_SIMPLE)
    tax_behavior = models.CharField(max_length=20, choices=TAX_BEHAVIOR_CHOICES, default=TAX_TAXED)
    is_active = models.BooleanField(default=True)

    class Meta:
        db_table = "inventory_product"
        ordering = ["name", "id"]
        indexes = [
            models.Index(fields=["company", "is_active"], name="inv_prod_company_active_idx"),
            models.Index(fields=["company", "category"], name="inv_prod_company_cat_idx"),
            models.Index(fields=["company", "brand"], name="inv_prod_company_brand_idx"),
        ]

    def __str__(self):
        return self.name

    def clean(self):
        super().clean()
        for field, message in (
            ("category", "La categoría pertenece a otra empresa."),
            ("brand", "La marca pertenece a otra empresa."),
            ("unit", "La unidad de medida pertenece a otra empresa."),
        ):
            reference = getattr(self, field)
            domain.ensure_same_company(self.company_id, reference, field=field, message=message)
        if self.tax_behavior != self.TAX_TAXED and self.pk and self.taxes.exists():
            raise ValidationError(
                {"tax_behavior": "Un producto exento o excluido no puede tener impuestos configurados."}
            )


class ProductAttributeUsage(models.Model):
    company = models.ForeignKey("companies.Company", on_delete=models.PROTECT, related_name="+")
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="attribute_usages")
    attribute = models.ForeignKey(ProductAttribute, on_delete=models.PROTECT, related_name="attribute_usages")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "inventory_product_attribute_usage"
        constraints = [
            models.UniqueConstraint(fields=["product", "attribute"], name="inv_unique_product_attribute"),
        ]
        indexes = [models.Index(fields=["company", "attribute"], name="inv_usage_company_attr_idx")]

    def __str__(self):
        return f"{self.product.name} · {self.attribute.name}"

    def clean(self):
        super().clean()
        domain.ensure_same_company(
            self.company_id, self.product, field="product", message="El producto pertenece a otra empresa."
        )
        domain.ensure_same_company(
            self.company_id, self.attribute, field="attribute", message="El atributo pertenece a otra empresa."
        )

    def save(self, *args, **kwargs):
        self.clean()
        return super().save(*args, **kwargs)


class ProductVariant(TenantOwnedModel):
    MODE_DIRECT = "direct"
    MODE_MARKUP = "markup"
    MODE_MARGIN = "margin"
    PRICE_MODE_CHOICES = [
        (MODE_DIRECT, "Precio directo"),
        (MODE_MARKUP, "Recargo sobre costo"),
        (MODE_MARGIN, "Margen deseado"),
    ]

    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="variants")
    sku = models.CharField(max_length=60)
    barcode = models.CharField(max_length=64, blank=True, default="")
    combination_key = models.CharField(max_length=255, blank=True, default="")
    is_default = models.BooleanField(default=False)
    cost = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal("0.0000"))
    base_price = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal("0.0000"))
    final_price = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal("0.0000"))
    tax_amount = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal("0.0000"))
    price_mode = models.CharField(max_length=20, choices=PRICE_MODE_CHOICES, default=MODE_DIRECT)
    markup_percent = models.DecimalField(max_digits=9, decimal_places=4, null=True, blank=True)
    margin_percent = models.DecimalField(max_digits=9, decimal_places=4, null=True, blank=True)
    price_includes_tax = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    position = models.PositiveIntegerField(default=0)

    class Meta:
        db_table = "inventory_product_variant"
        ordering = ["position", "id"]
        constraints = [
            models.UniqueConstraint(fields=["company", "sku"], name="inv_unique_variant_sku_company"),
            models.UniqueConstraint(fields=["product", "combination_key"], name="inv_unique_variant_combination"),
            models.UniqueConstraint(
                fields=["company", "barcode"],
                condition=~Q(barcode=""),
                name="inv_unique_variant_barcode_company",
            ),
            models.UniqueConstraint(
                fields=["product"], condition=Q(is_default=True), name="inv_one_default_variant"
            ),
        ]
        indexes = [
            models.Index(fields=["company", "barcode"], name="inv_var_company_barcode_idx"),
            models.Index(fields=["product", "is_active"], name="inv_variant_product_active_idx"),
        ]

    def __str__(self):
        return f"{self.product.name} · {self.sku}"

    def clean(self):
        super().clean()
        domain.ensure_same_company(
            self.company_id, self.product, field="product", message="El producto pertenece a otra empresa."
        )
        if self.cost < 0 or self.base_price < 0 or self.final_price < 0 or self.tax_amount < 0:
            raise ValidationError({"cost": "Los valores monetarios no pueden ser negativos."})
        if self.sku and not product_domain.is_valid_sku(self.sku):
            raise ValidationError(
                {"sku": "El SKU debe empezar por letra o número y solo admite A-Z, 0-9, punto, guion y guion bajo (máximo 60)."}
            )
        if self.barcode and not product_domain.is_valid_barcode(self.barcode):
            raise ValidationError(
                {"barcode": "El código de barras debe tener entre 4 y 64 caracteres A-Z, a-z, 0-9, punto, guion o guion bajo."}
            )
        if self.price_mode not in dict(self.PRICE_MODE_CHOICES):
            raise ValidationError({"price_mode": "El modo de precio no es válido."})
        if self.product_id and self.product.product_type == Product.TYPE_SIMPLE and not self.is_default:
            raise ValidationError({"is_default": "Un producto simple requiere su variante predeterminada."})


class ProductVariantAttributeValue(models.Model):
    company = models.ForeignKey("companies.Company", on_delete=models.PROTECT, related_name="+")
    variant = models.ForeignKey(ProductVariant, on_delete=models.CASCADE, related_name="attribute_values")
    attribute = models.ForeignKey(ProductAttribute, on_delete=models.PROTECT, related_name="+")
    value = models.ForeignKey(ProductAttributeValue, on_delete=models.PROTECT, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "inventory_product_variant_attribute_value"
        constraints = [
            models.UniqueConstraint(fields=["variant", "attribute"], name="inv_unique_variant_attribute"),
            models.UniqueConstraint(fields=["variant", "value"], name="inv_unique_variant_attribute_value"),
        ]

    def __str__(self):
        return f"{self.variant.sku} · {self.value.value}"

    def clean(self):
        super().clean()
        domain.ensure_same_company(
            self.company_id, self.variant, field="variant", message="La variante pertenece a otra empresa."
        )
        domain.ensure_same_company(
            self.company_id, self.attribute, field="attribute", message="El atributo pertenece a otra empresa."
        )
        if self.value_id and self.attribute_id and self.value.attribute_id != self.attribute_id:
            raise ValidationError({"value": "El valor no pertenece al atributo seleccionado."})

    def save(self, *args, **kwargs):
        self.clean()
        return super().save(*args, **kwargs)


class ProductTax(models.Model):
    company = models.ForeignKey("companies.Company", on_delete=models.PROTECT, related_name="+")
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="taxes")
    tax_id = models.CharField(max_length=50)
    code = models.CharField(max_length=20, blank=True, default="")
    name = models.CharField(max_length=120)
    rate = models.DecimalField(max_digits=7, decimal_places=4, default=Decimal("0.0000"))
    fixed_amount = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal("0.0000"))
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "inventory_product_tax"
        constraints = [models.UniqueConstraint(fields=["product", "tax_id"], name="inv_unique_product_tax")]
        ordering = ["id"]

    def __str__(self):
        return f"{self.product.name} · {self.name}"

    def clean(self):
        super().clean()
        domain.ensure_same_company(
            self.company_id, self.product, field="product", message="El producto pertenece a otra empresa."
        )
        if self.rate < 0 or self.fixed_amount < 0:
            raise ValidationError({"rate": "Los impuestos no pueden ser negativos."})

    def save(self, *args, **kwargs):
        self.clean()
        return super().save(*args, **kwargs)


class ProductImage(TenantOwnedModel):
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="images")
    image = models.FileField(upload_to=product_image_upload, max_length=255)
    thumbnail = models.FileField(upload_to=product_image_upload, max_length=255, blank=True)
    alt_text = models.CharField(max_length=160, blank=True, default="")
    position = models.PositiveIntegerField(default=0)
    is_primary = models.BooleanField(default=False)
    width = models.PositiveIntegerField(null=True, blank=True)
    height = models.PositiveIntegerField(null=True, blank=True)
    size = models.PositiveIntegerField(null=True, blank=True)
    checksum = models.CharField(max_length=64, blank=True, default="")
    # Imagen gestionada por NUVVI Media Storage (R2). Las filas heredadas sin
    # asset siguen usando los FileField locales hasta completar la migración.
    asset = models.ForeignKey(
        "media.MediaAsset",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="product_images",
    )

    class Meta:
        db_table = "inventory_product_image"
        ordering = ["-is_primary", "position", "id"]
        constraints = [
            models.UniqueConstraint(fields=["product"], condition=Q(is_primary=True), name="inv_one_primary_image"),
        ]
        indexes = [models.Index(fields=["company", "product"], name="inv_image_company_product_idx")]

    def __str__(self):
        return f"{self.product.name} · imagen {self.pk}"

    def clean(self):
        super().clean()
        domain.ensure_same_company(
            self.company_id, self.product, field="product", message="El producto pertenece a otra empresa."
        )

    def delete(self, *args, **kwargs):
        names = [
            field.name
            for field in (self.image, self.thumbnail)
            if field and field.name
        ]
        storages = [
            field.storage
            for field in (self.image, self.thumbnail)
            if field and field.name
        ]
        result = super().delete(*args, **kwargs)
        # Los archivos solo se eliminan cuando la transacción confirma: si la
        # escritura o la auditoría fallan, la fila y sus archivos siguen intactos.
        for storage, name in zip(storages, names):
            transaction.on_commit(lambda storage=storage, name=name: storage.delete(name))
        return result


class ProductPriceHistory(models.Model):
    company = models.ForeignKey("companies.Company", on_delete=models.PROTECT, related_name="+")
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="price_history")
    variant = models.ForeignKey(ProductVariant, on_delete=models.CASCADE, related_name="price_history")
    cost = models.DecimalField(max_digits=18, decimal_places=4)
    base_price = models.DecimalField(max_digits=18, decimal_places=4)
    final_price = models.DecimalField(max_digits=18, decimal_places=4)
    tax_amount = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal("0.0000"))
    margin_percent = models.DecimalField(max_digits=9, decimal_places=4, null=True, blank=True)
    markup_percent = models.DecimalField(max_digits=9, decimal_places=4, null=True, blank=True)
    price_mode = models.CharField(max_length=20)
    taxes_snapshot = models.JSONField(default=list, blank=True)
    reason = models.CharField(max_length=80, blank=True, default="")
    changed_by = models.ForeignKey(
        "accounts.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "inventory_product_price_history"
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["company", "variant", "-created_at"], name="inv_price_hist_variant_idx")]

    def __str__(self):
        return f"{self.variant.sku} · {self.created_at:%Y-%m-%d %H:%M}"


class ProductStockPolicy(models.Model):
    company = models.ForeignKey("companies.Company", on_delete=models.PROTECT, related_name="+")
    product = models.OneToOneField(Product, on_delete=models.CASCADE, related_name="stock_policy")
    min_stock = models.DecimalField(max_digits=18, decimal_places=3, default=Decimal("0.000"))
    max_stock = models.DecimalField(max_digits=18, decimal_places=3, null=True, blank=True)
    reorder_point = models.DecimalField(max_digits=18, decimal_places=3, null=True, blank=True)
    preferred_warehouse = models.ForeignKey(
        Warehouse, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    preferred_location = models.ForeignKey(
        StorageLocation, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    control_lots = models.BooleanField(default=False)
    control_serial_numbers = models.BooleanField(default=False)
    control_expiry = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "inventory_product_stock_policy"

    def __str__(self):
        return f"Política de inventario · {self.product.name}"

    def clean(self):
        super().clean()
        domain.ensure_same_company(
            self.company_id, self.product, field="product", message="El producto pertenece a otra empresa."
        )
        domain.ensure_same_company(
            self.company_id,
            self.preferred_warehouse,
            field="preferred_warehouse",
            message="El almacén pertenece a otra empresa.",
        )
        domain.ensure_same_company(
            self.company_id,
            self.preferred_location,
            field="preferred_location",
            message="La ubicación pertenece a otra empresa.",
        )
        for value, field in (
            (self.min_stock, "min_stock"),
            (self.max_stock, "max_stock"),
            (self.reorder_point, "reorder_point"),
        ):
            if value is not None and value < 0:
                raise ValidationError({field: "Los valores de stock no pueden ser negativos."})
        if self.max_stock is not None and self.min_stock is not None and self.min_stock > self.max_stock:
            raise ValidationError({"max_stock": "El stock máximo no puede ser menor que el mínimo."})
        if self.preferred_location_id:
            if self.preferred_warehouse_id and self.preferred_location.warehouse_id != self.preferred_warehouse_id:
                raise ValidationError({"preferred_location": "La ubicación no pertenece al almacén seleccionado."})
            if not self.preferred_warehouse_id:
                self.preferred_warehouse_id = self.preferred_location.warehouse_id
        if self.control_lots or self.control_serial_numbers or self.control_expiry:
            raise ValidationError(
                {"control_lots": "El control por lotes, series y vencimientos estará disponible en una fase posterior."}
            )

    def save(self, *args, **kwargs):
        self.clean()
        return super().save(*args, **kwargs)


class StockProtectedQuerySet(models.QuerySet):
    """Bloquea escrituras masivas que eluden validaciones y bloqueo de servicios."""

    def update(self, **kwargs):
        raise ValidationError("Las escrituras masivas de stock no están permitidas.")

    def delete(self):
        raise ValidationError("Las eliminaciones masivas de stock no están permitidas.")

    def bulk_create(self, objs, **kwargs):
        raise ValidationError("Las creaciones masivas de stock no están permitidas.")

    def bulk_update(self, objs, fields, **kwargs):
        raise ValidationError("Las escrituras masivas de stock no están permitidas.")


class StockBalance(models.Model):
    objects = StockProtectedQuerySet.as_manager()
    company = models.ForeignKey("companies.Company", on_delete=models.PROTECT, related_name="+")
    variant = models.ForeignKey(ProductVariant, on_delete=models.PROTECT, related_name="stock_balances")
    location = models.ForeignKey(StorageLocation, on_delete=models.PROTECT, related_name="stock_balances")
    quantity = models.DecimalField(max_digits=18, decimal_places=3, default=Decimal("0"))
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "inventory_stock_balance"
        constraints = [
            models.UniqueConstraint(fields=["company", "variant", "location"], name="inv_stock_balance_unique"),
            models.CheckConstraint(condition=Q(quantity__gte=0), name="inv_stock_balance_nonnegative"),
        ]

    def clean(self):
        domain.ensure_same_company(self.company_id, self.variant, field="variant", message="Variante de otra empresa.")
        domain.ensure_same_company(self.company_id, self.location, field="location", message="Ubicación de otra empresa.")
        if self.quantity < 0:
            raise ValidationError({"quantity": "El saldo no puede ser negativo."})

    def save(self, *args, **kwargs):
        self.clean()
        return super().save(*args, **kwargs)


class StockMovement(models.Model):
    objects = StockProtectedQuerySet.as_manager()
    INITIAL = "initial"
    IN = "in"
    OUT = "out"
    TRANSFER = "transfer"
    REVERSAL = "reversal"
    TYPES = [(INITIAL, "Saldo inicial"), (IN, "Entrada"), (OUT, "Salida"), (TRANSFER, "Traslado"), (REVERSAL, "Reversión")]
    DRAFT = "draft"
    CONFIRMED = "confirmed"
    REVERSED = "reversed"
    STATUSES = [(DRAFT, "Borrador"), (CONFIRMED, "Confirmado"), (REVERSED, "Revertido")]
    company = models.ForeignKey("companies.Company", on_delete=models.PROTECT, related_name="+")
    sequence = models.PositiveIntegerField(null=True, blank=True)
    movement_type = models.CharField(max_length=12, choices=TYPES)
    status = models.CharField(max_length=12, choices=STATUSES, default=DRAFT)
    reason = models.CharField(max_length=255)
    reference = models.CharField(max_length=120, blank=True, default="")
    observations = models.TextField(blank=True, default="")
    idempotency_key = models.UUIDField(null=True, blank=True)
    payload_hash = models.CharField(max_length=64, blank=True, default="")
    source_location = models.ForeignKey(
        StorageLocation, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    destination_location = models.ForeignKey(
        StorageLocation, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    reversal_of = models.OneToOneField("self", on_delete=models.PROTECT, null=True, blank=True, related_name="reversal")
    created_by = models.ForeignKey("accounts.User", on_delete=models.SET_NULL, null=True, related_name="+")
    confirmed_by = models.ForeignKey("accounts.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "inventory_stock_movement"
        ordering = ["-id"]
        constraints = [
            models.UniqueConstraint(fields=["company", "sequence"], name="inv_move_company_sequence"),
            models.UniqueConstraint(fields=["company", "idempotency_key"], name="inv_move_company_idempotency"),
            models.CheckConstraint(
                condition=(
                    Q(
                        movement_type="transfer",
                        source_location__isnull=False,
                        destination_location__isnull=False,
                    )
                    & ~Q(source_location=models.F("destination_location"))
                )
                | (
                    ~Q(movement_type="transfer")
                    & Q(source_location__isnull=True, destination_location__isnull=True)
                ),
                name="inv_transfer_locations",
            ),
        ]

    def clean(self):
        if self.movement_type == self.TRANSFER:
            if not self.source_location_id or not self.destination_location_id:
                raise ValidationError({"source_location": "El traslado requiere origen y destino."})
            if self.source_location_id == self.destination_location_id:
                raise ValidationError({"destination_location": "El destino debe ser distinto del origen."})
            if (
                self.source_location.company_id != self.company_id
                or self.destination_location.company_id != self.company_id
            ):
                raise ValidationError({"source_location": "Las ubicaciones pertenecen a otra empresa."})
        elif self.source_location_id or self.destination_location_id:
            raise ValidationError({"source_location": "Solo los traslados tienen origen y destino."})

    def save(self, *args, **kwargs):
        self.clean()
        if self.reversal_of_id and (self.reversal_of.company_id != self.company_id or self.movement_type != self.REVERSAL):
            raise ValidationError({"reversal_of": "La reversión debe pertenecer a la misma empresa."})
        if self.pk:
            old = type(self).objects.get(pk=self.pk)
            if old.status != self.DRAFT:
                immutable = ("company_id", "sequence", "movement_type", "reason", "reference", "observations", "idempotency_key", "payload_hash", "source_location_id", "destination_location_id", "reversal_of_id", "created_by_id", "confirmed_by_id", "confirmed_at")
                if any(getattr(old, name) != getattr(self, name) for name in immutable) or not (
                    old.status == self.status or (old.status == self.CONFIRMED and self.status == self.REVERSED)
                ):
                    raise ValidationError("El movimiento confirmado es inmutable.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        if self.status != self.DRAFT:
            raise ValidationError("El movimiento confirmado es inmutable.")
        return super().delete(*args, **kwargs)


class StockMovementLine(models.Model):
    objects = StockProtectedQuerySet.as_manager()
    DIRECTION_OUT = "out"
    DIRECTION_IN = "in"
    DIRECTIONS = [(DIRECTION_OUT, "Salida"), (DIRECTION_IN, "Entrada")]
    company = models.ForeignKey("companies.Company", on_delete=models.PROTECT, related_name="+")
    movement = models.ForeignKey(StockMovement, on_delete=models.PROTECT, related_name="lines")
    variant = models.ForeignKey(ProductVariant, on_delete=models.PROTECT, related_name="stock_movement_lines")
    location = models.ForeignKey(StorageLocation, on_delete=models.PROTECT, related_name="stock_movement_lines")
    direction = models.CharField(max_length=3, choices=DIRECTIONS, default=DIRECTION_IN)
    quantity = models.DecimalField(max_digits=18, decimal_places=3)
    balance_before = models.DecimalField(max_digits=18, decimal_places=3, null=True, blank=True)
    balance_after = models.DecimalField(max_digits=18, decimal_places=3, null=True, blank=True)

    class Meta:
        db_table = "inventory_stock_movement_line"
        constraints = [
            models.CheckConstraint(condition=Q(quantity__gt=0), name="inv_move_line_positive"),
            models.UniqueConstraint(fields=["movement", "variant", "location"], name="inv_move_line_unique"),
        ]

    def clean(self):
        if self.movement_id:
            if self.company_id != self.movement.company_id:
                raise ValidationError({"company": "El movimiento pertenece a otra empresa."})
            domain.ensure_same_company(self.movement.company_id, self.variant, field="variant", message="Variante de otra empresa.")
            domain.ensure_same_company(self.movement.company_id, self.location, field="location", message="Ubicación de otra empresa.")
            movement = self.movement
            if movement.movement_type == StockMovement.TRANSFER:
                expected = movement.source_location_id if self.direction == self.DIRECTION_OUT else movement.destination_location_id
                if self.location_id != expected:
                    raise ValidationError({"location": "La ubicación no corresponde al origen/destino del traslado."})
            elif movement.movement_type != StockMovement.REVERSAL:
                expected = self.DIRECTION_OUT if movement.movement_type == StockMovement.OUT else self.DIRECTION_IN
                if self.direction != expected:
                    raise ValidationError({"direction": "La dirección no corresponde al tipo de movimiento."})
        if self.quantity <= 0:
            raise ValidationError({"quantity": "La cantidad debe ser positiva."})

    def save(self, *args, **kwargs):
        if self.movement_id and not self.company_id:
            self.company_id = self.movement.company_id
        self.clean()
        if self.pk and StockMovementLine.objects.filter(pk=self.pk).exclude(movement__status=StockMovement.DRAFT).exists():
            raise ValidationError("Las líneas confirmadas son inmutables.")
        if not self.pk and self.movement.status != StockMovement.DRAFT:
            raise ValidationError("No se pueden añadir líneas a movimientos confirmados.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        if self.movement.status != StockMovement.DRAFT:
            raise ValidationError("Las líneas confirmadas son inmutables.")
        return super().delete(*args, **kwargs)


@receiver(post_delete, sender=ProductImage)
def _cleanup_product_image_asset(sender, instance, **kwargs):
    """Elimina el activo de media cuando la imagen deja de existir."""
    if not instance.asset_id:
        return
    from apps.media.services import delete_asset_on_commit

    delete_asset_on_commit(instance.asset)
