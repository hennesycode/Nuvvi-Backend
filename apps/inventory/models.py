from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.db.models.functions import Lower

from . import domain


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
        if self.pk and not self.is_active:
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

    def deactivation_blocker(self):
        if self.is_default:
            return "No puedes desactivar la unidad de medida predeterminada."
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
