from __future__ import annotations

import uuid
from decimal import Decimal

from django.conf import settings
from django.db import models


class PosConfig(models.Model):
    """Configuración POS por empresa y ambiente (MATIAS type_document_id=20 / FEV)."""

    DOC_MODE_POS_EQUIVALENT = "pos_equivalent"
    DOC_MODE_FEV = "fev"
    DOC_MODES = [
        (DOC_MODE_POS_EQUIVALENT, "Documento Equivalente POS (tipo 20)"),
        (DOC_MODE_FEV, "Factura Electrónica de Venta (tipo 7)"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey("companies.Company", on_delete=models.CASCADE, related_name="pos_configs")
    environment = models.CharField(max_length=20, default="sandbox")
    default_document_mode = models.CharField(max_length=24, choices=DOC_MODES, default=DOC_MODE_POS_EQUIVALENT)
    pos_resolution_number = models.CharField(max_length=80, blank=True, default="")
    pos_prefix = models.CharField(max_length=20, blank=True, default="")
    fev_resolution_number = models.CharField(max_length=80, blank=True, default="")
    fev_prefix = models.CharField(max_length=20, blank=True, default="")
    default_customer = models.ForeignKey(
        "contacts.CommercialContact",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    software_owner_name = models.CharField(max_length=160, blank=True, default="")
    software_company_name = models.CharField(max_length=160, blank=True, default="NUVVI")
    software_name = models.CharField(max_length=160, blank=True, default="NUVVI POS")
    thermal_paper_width_mm = models.PositiveSmallIntegerField(default=80)
    auto_print_receipt = models.BooleanField(default=True)
    require_open_shift = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "pos_config"
        constraints = [
            models.UniqueConstraint(fields=["company", "environment"], name="pos_cfg_comp_env_uniq"),
        ]


class PosEstablishment(models.Model):
    """Establecimiento / sede comercial conectada a bodega y ubicación de inventario."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey("companies.Company", on_delete=models.CASCADE, related_name="pos_establishments")
    environment = models.CharField(max_length=20, default="sandbox")
    name = models.CharField(max_length=140)
    code = models.CharField(max_length=30)
    address = models.CharField(max_length=255, blank=True, default="")
    city_id = models.CharField(max_length=20, blank=True, default="149")
    city_name = models.CharField(max_length=100, blank=True, default="Bogotá")
    phone = models.CharField(max_length=40, blank=True, default="")
    warehouse = models.ForeignKey(
        "inventory.Warehouse",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="pos_establishments",
    )
    default_location = models.ForeignKey(
        "inventory.StorageLocation",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="pos_establishments",
    )
    is_default = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "pos_establishment"
        ordering = ["-is_default", "name"]
        constraints = [
            models.UniqueConstraint(fields=["company", "environment", "code"], name="pos_est_comp_env_code_uniq"),
        ]


class PosRegister(models.Model):
    """Caja / terminal física de punto de venta (mapea a MATIAS `point_of_sale`)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey("companies.Company", on_delete=models.CASCADE, related_name="pos_registers")
    environment = models.CharField(max_length=20, default="sandbox")
    establishment = models.ForeignKey(PosEstablishment, on_delete=models.PROTECT, related_name="registers")
    location = models.ForeignKey(
        "inventory.StorageLocation",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="pos_registers",
    )
    name = models.CharField(max_length=120)
    terminal_number = models.CharField(max_length=40)
    cashier_type = models.CharField(max_length=80, default="Caja principal")
    sales_code_prefix = models.CharField(max_length=30, default="POS")
    resolution_number = models.CharField(max_length=80, blank=True, default="")
    prefix = models.CharField(max_length=20, blank=True, default="")
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "pos_register"
        ordering = ["establishment__name", "name"]
        constraints = [
            models.UniqueConstraint(
                fields=["company", "environment", "terminal_number"],
                name="pos_reg_comp_env_terminal_uniq",
            ),
        ]


class PosShift(models.Model):
    """Turno operativo y arqueo de apertura/cierre de una caja POS."""

    STATUS_OPEN = "open"
    STATUS_CLOSED = "closed"
    STATUSES = [
        (STATUS_OPEN, "Abierto"),
        (STATUS_CLOSED, "Cerrado"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey("companies.Company", on_delete=models.CASCADE, related_name="pos_shifts")
    environment = models.CharField(max_length=20, default="sandbox")
    register = models.ForeignKey(PosRegister, on_delete=models.PROTECT, related_name="shifts")
    cashier = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="pos_shifts")
    status = models.CharField(max_length=16, choices=STATUSES, default=STATUS_OPEN)
    opened_at = models.DateTimeField(auto_now_add=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    opening_cash_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    expected_cash_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    counted_cash_amount = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    cash_difference = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    opening_notes = models.CharField(max_length=255, blank=True, default="")
    closing_notes = models.CharField(max_length=255, blank=True, default="")
    metadata = models.JSONField(default=dict, blank=True)

    class Meta:
        db_table = "pos_shift"
        ordering = ["-opened_at"]
        indexes = [
            models.Index(fields=["company", "environment", "status"], name="pos_shift_comp_env_st_idx"),
            models.Index(fields=["register", "status"], name="pos_shift_reg_st_idx"),
        ]


class PosCashMovement(models.Model):
    """Ingresos y retiros manuales de efectivo dentro de un turno abierto."""

    TYPE_CASH_IN = "cash_in"
    TYPE_CASH_OUT = "cash_out"
    TYPES = [
        (TYPE_CASH_IN, "Ingreso de efectivo"),
        (TYPE_CASH_OUT, "Retiro / egreso de efectivo"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey("companies.Company", on_delete=models.CASCADE, related_name="pos_cash_movements")
    shift = models.ForeignKey(PosShift, on_delete=models.CASCADE, related_name="cash_movements")
    movement_type = models.CharField(max_length=16, choices=TYPES)
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    reason = models.CharField(max_length=255)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "pos_cash_movement"
        ordering = ["-created_at"]


class PosFavoriteProduct(models.Model):
    """Productos o variantes marcados como favoritos para acceso rápido en POS."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey("companies.Company", on_delete=models.CASCADE, related_name="pos_favorites")
    environment = models.CharField(max_length=20, default="sandbox")
    product = models.ForeignKey("inventory.Product", on_delete=models.CASCADE, related_name="pos_favorites")
    variant = models.ForeignKey(
        "inventory.ProductVariant", on_delete=models.CASCADE, null=True, blank=True, related_name="pos_favorites"
    )
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "pos_favorite_product"
        constraints = [
            models.UniqueConstraint(
                fields=["company", "environment", "product", "variant"],
                name="pos_fav_comp_env_prod_var_uniq",
            ),
        ]


class PosSale(models.Model):
    """Venta POS con estados comercial, pago, fiscal, inventario y entrega separados."""

    COMMERCIAL_DRAFT = "draft"
    COMMERCIAL_SUSPENDED = "suspended"
    COMMERCIAL_DISCARDED = "discarded"
    COMMERCIAL_STATUSES = [
        (COMMERCIAL_DRAFT, "Borrador"),
        (COMMERCIAL_SUSPENDED, "Suspendida"),
        (COMMERCIAL_DISCARDED, "Descartada"),
    ]

    PAYMENT_UNPAID = "unpaid"
    FISCAL_PENDING = "pending"
    INVENTORY_NONE = "none"
    DELIVERY_PENDING = "pending"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey("companies.Company", on_delete=models.CASCADE, related_name="pos_sales")
    environment = models.CharField(max_length=20, default="sandbox")
    establishment = models.ForeignKey(PosEstablishment, on_delete=models.PROTECT, related_name="sales")
    register = models.ForeignKey(PosRegister, on_delete=models.PROTECT, related_name="sales")
    shift = models.ForeignKey(PosShift, on_delete=models.PROTECT, related_name="sales")
    cashier = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="pos_sales")
    customer = models.ForeignKey(
        "contacts.CommercialContact", on_delete=models.SET_NULL, null=True, blank=True, related_name="pos_sales"
    )
    customer_name = models.CharField(max_length=200, default="Consumidor final")
    customer_dni = models.CharField(max_length=40, default="222222222222")
    customer_snapshot = models.JSONField(default=dict, blank=True)
    document_mode = models.CharField(
        max_length=24, choices=PosConfig.DOC_MODES, default=PosConfig.DOC_MODE_POS_EQUIVALENT
    )
    commercial_status = models.CharField(max_length=20, choices=COMMERCIAL_STATUSES, default=COMMERCIAL_DRAFT)
    payment_status = models.CharField(max_length=20, default=PAYMENT_UNPAID)
    fiscal_status = models.CharField(max_length=20, default=FISCAL_PENDING)
    inventory_status = models.CharField(max_length=20, default=INVENTORY_NONE)
    delivery_status = models.CharField(max_length=20, default=DELIVERY_PENDING)
    general_discount_type = models.CharField(max_length=16, blank=True, default="")
    general_discount_value = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal("0.0000"))
    subtotal_gross = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    discount_total = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    subtotal_net = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    tax_total = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    rounding_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    total = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    notes = models.CharField(max_length=255, blank=True, default="")
    version = models.PositiveIntegerField(default=1)
    suspended_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "pos_sale"
        ordering = ["-updated_at"]
        indexes = [
            models.Index(fields=["company", "environment", "commercial_status"], name="pos_sale_comp_env_st_idx"),
            models.Index(fields=["register", "commercial_status"], name="pos_sale_reg_st_idx"),
        ]


class PosSaleLine(models.Model):
    """Línea comercial de una venta POS con snapshot de precios, descuentos e impuestos."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    sale = models.ForeignKey(PosSale, on_delete=models.CASCADE, related_name="lines")
    position = models.PositiveIntegerField(default=0)
    product = models.ForeignKey("inventory.Product", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    variant = models.ForeignKey(
        "inventory.ProductVariant", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    product_name = models.CharField(max_length=200)
    variant_sku = models.CharField(max_length=60, blank=True, default="")
    variant_label = models.CharField(max_length=200, blank=True, default="")
    barcode = models.CharField(max_length=64, blank=True, default="")
    unit_code = models.CharField(max_length=40, blank=True, default="")
    unit_name = models.CharField(max_length=80, blank=True, default="")
    allow_decimal_quantity = models.BooleanField(default=False)
    quantity = models.DecimalField(max_digits=18, decimal_places=3, default=Decimal("1.000"))
    unit_price = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal("0.0000"))
    original_unit_price = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal("0.0000"))
    price_overridden = models.BooleanField(default=False)
    price_includes_tax = models.BooleanField(default=False)
    discount_type = models.CharField(max_length=16, blank=True, default="")
    discount_value = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal("0.0000"))
    discount_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    global_discount_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    gross_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    net_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    tax_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    total = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    taxes_snapshot = models.JSONField(default=list, blank=True)
    notes = models.CharField(max_length=200, blank=True, default="")

    class Meta:
        db_table = "pos_sale_line"
        ordering = ["position", "id"]


class PosSaleLineTax(models.Model):
    line = models.ForeignKey(PosSaleLine, on_delete=models.CASCADE, related_name="taxes")
    tax_id = models.CharField(max_length=50)
    code = models.CharField(max_length=20, blank=True, default="")
    name = models.CharField(max_length=120)
    rate = models.DecimalField(max_digits=9, decimal_places=4, default=Decimal("0.0000"))
    kind = models.CharField(max_length=10, default="percent")
    taxable_base = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    position = models.PositiveIntegerField(default=0)

    class Meta:
        db_table = "pos_sale_line_tax"
        ordering = ["position", "id"]


class PosSaleAudit(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    sale = models.ForeignKey(PosSale, on_delete=models.CASCADE, related_name="audit_logs")
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    action = models.CharField(max_length=60)
    details = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "pos_sale_audit"
        ordering = ["-created_at"]
