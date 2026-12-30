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
    PAPER_58MM = "58mm"
    PAPER_80MM = "80mm"
    PAPER_LETTER = "letter"
    PAPER_SIZES = [
        (PAPER_58MM, "Térmica 58 mm"),
        (PAPER_80MM, "Térmica 80 mm"),
        (PAPER_LETTER, "Carta"),
    ]

    thermal_paper_width_mm = models.PositiveSmallIntegerField(default=80)
    print_paper_size = models.CharField(max_length=16, choices=PAPER_SIZES, default=PAPER_80MM)
    print_trade_name = models.CharField(max_length=160, blank=True, default="")
    print_address = models.CharField(max_length=255, blank=True, default="")
    print_contact_info = models.CharField(max_length=160, blank=True, default="")
    print_footer_message = models.CharField(max_length=255, blank=True, default="¡Gracias por tu compra!")
    print_show_cashier = models.BooleanField(default=True)
    print_show_payment_methods = models.BooleanField(default=True)
    print_margin_mm = models.PositiveSmallIntegerField(default=4)
    print_font_size_px = models.PositiveSmallIntegerField(default=11)
    print_logo_asset = models.ForeignKey(
        "media.MediaAsset", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    auto_print_receipt = models.BooleanField(default=True)
    require_open_shift = models.BooleanField(default=True)
    blind_cash_count = models.BooleanField(default=False)
    require_supervisor_for_difference = models.BooleanField(default=True)
    cash_difference_tolerance = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    cash_denominations = models.JSONField(default=list, blank=True)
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
    STATUS_CLOSING = "closing"
    STATUS_CLOSED = "closed"
    STATUSES = [
        (STATUS_OPEN, "Abierto"),
        (STATUS_CLOSING, "En cierre"),
        (STATUS_CLOSED, "Cerrado"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey("companies.Company", on_delete=models.CASCADE, related_name="pos_shifts")
    environment = models.CharField(max_length=20, default="sandbox")
    shift_number = models.CharField(max_length=40, blank=True, default="", db_index=True)
    register = models.ForeignKey(PosRegister, on_delete=models.PROTECT, related_name="shifts")
    cashier = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="pos_shifts")
    status = models.CharField(max_length=16, choices=STATUSES, default=STATUS_OPEN)
    opened_at = models.DateTimeField(auto_now_add=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    closing_idempotency_key = models.UUIDField(null=True, blank=True)
    opening_cash_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    expected_cash_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    reconciled_expected_cash = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    cash_discrepancy_detected = models.BooleanField(default=False)
    counted_cash_amount = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    cash_difference = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    cash_delivered_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    cash_kept_in_drawer = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    next_shift_base_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    denomination_counts = models.JSONField(default=dict, blank=True)
    opening_notes = models.CharField(max_length=255, blank=True, default="")
    closing_notes = models.CharField(max_length=255, blank=True, default="")
    difference_reason = models.CharField(max_length=255, blank=True, default="")
    authorized_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    pending_fiscal_count_at_close = models.PositiveIntegerField(default=0)
    metadata = models.JSONField(default=dict, blank=True)

    class Meta:
        db_table = "pos_shift"
        ordering = ["-opened_at"]
        constraints = [
            models.UniqueConstraint(fields=["company", "closing_idempotency_key"], name="pos_shift_comp_close_idem_uniq"),
        ]
        indexes = [
            models.Index(fields=["company", "environment", "status"], name="pos_shift_comp_env_st_idx"),
            models.Index(fields=["register", "status"], name="pos_shift_reg_st_idx"),
        ]


class PosCashMovement(models.Model):
    """Ingresos, retiros, entregas y ajustes compensatorios inmutables dentro de un turno."""

    TYPE_CASH_IN = "cash_in"
    TYPE_CASH_OUT = "cash_out"
    TYPE_SECURITY_DROP = "security_drop"
    TYPE_ADJ_IN = "adj_in"
    TYPE_ADJ_OUT = "adj_out"
    TYPE_HANDOVER = "cash_handover"
    TYPES = [
        (TYPE_CASH_IN, "Ingreso adicional de efectivo"),
        (TYPE_CASH_OUT, "Retiro de efectivo"),
        (TYPE_SECURITY_DROP, "Retiro parcial de seguridad"),
        (TYPE_ADJ_IN, "Ajuste autorizado (+)"),
        (TYPE_ADJ_OUT, "Ajuste autorizado (-)"),
        (TYPE_HANDOVER, "Entrega de efectivo al responsable"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey("companies.Company", on_delete=models.CASCADE, related_name="pos_cash_movements")
    shift = models.ForeignKey(PosShift, on_delete=models.CASCADE, related_name="cash_movements")
    movement_type = models.CharField(max_length=16, choices=TYPES)
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    reason = models.CharField(max_length=255)
    reference = models.CharField(max_length=120, blank=True, default="")
    authorized_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    def delete(self, *args, **kwargs):
        raise ValueError("Los movimientos de efectivo confirmados son inmutables; registra una operación compensatoria.")

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValueError("Los movimientos de efectivo confirmados son inmutables.")
        return super().save(*args, **kwargs)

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
    COMMERCIAL_CONFIRMED = "confirmed"
    COMMERCIAL_DISCARDED = "discarded"
    COMMERCIAL_CANCELLED = "cancelled"
    COMMERCIAL_STATUSES = [
        (COMMERCIAL_DRAFT, "Borrador"),
        (COMMERCIAL_SUSPENDED, "Suspendida"),
        (COMMERCIAL_CONFIRMED, "Confirmada"),
        (COMMERCIAL_DISCARDED, "Descartada"),
        (COMMERCIAL_CANCELLED, "Cancelada"),
    ]

    PAYMENT_UNPAID = "unpaid"
    PAYMENT_PARTIAL = "partial"
    PAYMENT_CREDIT = "credit"
    PAYMENT_PAID = "paid"
    PAYMENT_REVERSED = "reversed"
    PAYMENT_STATUSES = [
        (PAYMENT_UNPAID, "Pendiente"),
        (PAYMENT_PARTIAL, "Pago parcial / Mixto"),
        (PAYMENT_CREDIT, "A crédito"),
        (PAYMENT_PAID, "Registrado"),
        (PAYMENT_REVERSED, "Reversado"),
    ]

    FISCAL_PENDING = "pending"
    FISCAL_PROCESSING = "processing"
    FISCAL_ACCEPTED = "accepted"
    FISCAL_REJECTED = "rejected"
    FISCAL_UNCERTAIN = "uncertain"
    FISCAL_STATUSES = [
        (FISCAL_PENDING, "Pendiente"),
        (FISCAL_PROCESSING, "Procesando"),
        (FISCAL_ACCEPTED, "Aceptado"),
        (FISCAL_REJECTED, "Rechazado"),
        (FISCAL_UNCERTAIN, "Incierto"),
    ]

    INVENTORY_NONE = "none"
    INVENTORY_RESERVED = "reserved"
    INVENTORY_DEDUCTED = "deducted"
    INVENTORY_REVERSED = "reversed"
    INVENTORY_STATUSES = [
        (INVENTORY_NONE, "Pendiente"),
        (INVENTORY_RESERVED, "Reservado"),
        (INVENTORY_DEDUCTED, "Descontado"),
        (INVENTORY_REVERSED, "Reversado"),
    ]

    DELIVERY_PENDING = "pending"
    DELIVERY_COMPLETED = "completed"
    DELIVERY_STATUSES = [
        (DELIVERY_PENDING, "Pendiente"),
        (DELIVERY_COMPLETED, "Realizada"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey("companies.Company", on_delete=models.CASCADE, related_name="pos_sales")
    environment = models.CharField(max_length=20, default="sandbox")
    sale_number = models.CharField(max_length=40, blank=True, default="", db_index=True)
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
    sales_invoice = models.ForeignKey(
        "invoicing.SalesInvoice", on_delete=models.SET_NULL, null=True, blank=True, related_name="pos_sales"
    )
    document_uuid = models.UUIDField(null=True, blank=True, db_index=True)
    fiscal_number = models.CharField(max_length=40, blank=True, default="")
    cude = models.CharField(max_length=128, blank=True, default="")
    qr_url = models.TextField(blank=True, default="")
    qr_data = models.TextField(blank=True, default="")
    fiscal_metadata = models.JSONField(default=dict, blank=True)
    last_fiscal_error = models.TextField(blank=True, default="")
    commercial_status = models.CharField(max_length=20, choices=COMMERCIAL_STATUSES, default=COMMERCIAL_DRAFT)
    payment_status = models.CharField(max_length=20, choices=PAYMENT_STATUSES, default=PAYMENT_UNPAID)
    fiscal_status = models.CharField(max_length=20, choices=FISCAL_STATUSES, default=FISCAL_PENDING)
    inventory_status = models.CharField(max_length=20, choices=INVENTORY_STATUSES, default=INVENTORY_NONE)
    delivery_status = models.CharField(max_length=20, choices=DELIVERY_STATUSES, default=DELIVERY_PENDING)
    general_discount_type = models.CharField(max_length=16, blank=True, default="")
    general_discount_value = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal("0.0000"))
    subtotal_gross = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    discount_total = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    subtotal_net = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    tax_total = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    rounding_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    total = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    paid_total = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    credit_total = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    credit_due_date = models.DateField(null=True, blank=True)
    credit_days = models.PositiveIntegerField(null=True, blank=True)
    change_total = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    quota_balance = models.ForeignKey(
        "billing.SubscriptionModuleBalance", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    quota_state = models.CharField(max_length=20, default="none")
    inventory_movement = models.ForeignKey(
        "inventory.StockMovement", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    notes = models.CharField(max_length=255, blank=True, default="")
    version = models.PositiveIntegerField(default=1)
    suspended_at = models.DateTimeField(null=True, blank=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    fiscal_validated_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "pos_sale"
        ordering = ["-updated_at"]
        indexes = [
            models.Index(fields=["company", "environment", "commercial_status"], name="pos_sale_comp_env_st_idx"),
            models.Index(fields=["register", "commercial_status"], name="pos_sale_reg_st_idx"),
            models.Index(fields=["company", "environment", "fiscal_status"], name="pos_sale_comp_env_fis_idx"),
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


class PosPaymentMethod(models.Model):
    """Medios de pago comerciales por empresa mapeados al catálogo fiscal MATIAS/DIAN."""

    CATEGORY_CASH = "cash"
    CATEGORY_CARD = "card"
    CATEGORY_TRANSFER = "transfer"
    CATEGORY_OTHER = "other"
    CATEGORIES = [
        (CATEGORY_CASH, "Efectivo"),
        (CATEGORY_CARD, "Tarjeta"),
        (CATEGORY_TRANSFER, "Transferencia / Billetera"),
        (CATEGORY_OTHER, "Otro medio"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey("companies.Company", on_delete=models.CASCADE, related_name="pos_payment_methods")
    environment = models.CharField(max_length=20, default="sandbox")
    name = models.CharField(max_length=80)
    code = models.CharField(max_length=32)
    category = models.CharField(max_length=16, choices=CATEGORIES, default=CATEGORY_OTHER)
    fiscal_payment_method_id = models.PositiveIntegerField(default=1)
    means_payment_id = models.PositiveIntegerField(default=10)
    means_payment_name = models.CharField(max_length=120, blank=True, default="")
    affects_cash_drawer = models.BooleanField(default=False)
    requires_reference = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    sort_order = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "pos_payment_method"
        ordering = ["sort_order", "name"]
        constraints = [
            models.UniqueConstraint(fields=["company", "environment", "code"], name="pos_pm_comp_env_code_uniq"),
        ]


class PosCheckoutAttempt(models.Model):
    """Registro idempotente de un intento de confirmación de cobro POS."""

    STATUS_PENDING = "pending"
    STATUS_CONFIRMED = "confirmed"
    STATUS_FAILED = "failed"
    STATUSES = [
        (STATUS_PENDING, "Pendiente"),
        (STATUS_CONFIRMED, "Confirmado"),
        (STATUS_FAILED, "Fallido"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey("companies.Company", on_delete=models.CASCADE, related_name="pos_checkout_attempts")
    environment = models.CharField(max_length=20, default="sandbox")
    sale = models.ForeignKey(PosSale, on_delete=models.CASCADE, related_name="checkout_attempts")
    register = models.ForeignKey(PosRegister, on_delete=models.PROTECT, related_name="+")
    shift = models.ForeignKey(PosShift, on_delete=models.PROTECT, related_name="+")
    cashier = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    idempotency_key = models.UUIDField()
    status = models.CharField(max_length=16, choices=STATUSES, default=STATUS_PENDING)
    total_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    received_total = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    applied_total = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    change_total = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    error_code = models.CharField(max_length=60, blank=True, default="")
    error_message = models.CharField(max_length=255, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "pos_checkout_attempt"
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(fields=["company", "idempotency_key"], name="pos_chk_comp_idem_uniq"),
        ]


class PosSalePayment(models.Model):
    """Pago individual aplicado a una venta POS (soporta pagos combinados)."""

    STATUS_REGISTERED = "registered"
    STATUS_REVERSED = "reversed"
    STATUSES = [
        (STATUS_REGISTERED, "Registrado"),
        (STATUS_REVERSED, "Reversado"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey("companies.Company", on_delete=models.CASCADE, related_name="pos_sale_payments")
    environment = models.CharField(max_length=20, default="sandbox")
    sale = models.ForeignKey(PosSale, on_delete=models.CASCADE, related_name="payments")
    checkout_attempt = models.ForeignKey(
        PosCheckoutAttempt, on_delete=models.SET_NULL, null=True, blank=True, related_name="payments"
    )
    register = models.ForeignKey(PosRegister, on_delete=models.PROTECT, related_name="payments")
    shift = models.ForeignKey(PosShift, on_delete=models.PROTECT, related_name="payments")
    cashier = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="pos_payments")
    payment_method = models.ForeignKey(PosPaymentMethod, on_delete=models.PROTECT, related_name="payments")
    payment_method_name = models.CharField(max_length=80)
    category = models.CharField(max_length=16, default=PosPaymentMethod.CATEGORY_OTHER)
    fiscal_payment_method_id = models.PositiveIntegerField(default=1)
    means_payment_id = models.PositiveIntegerField(default=10)
    affects_cash_drawer = models.BooleanField(default=False)
    received_amount = models.DecimalField(max_digits=18, decimal_places=2)
    applied_amount = models.DecimalField(max_digits=18, decimal_places=2)
    change_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    reference = models.CharField(max_length=120, blank=True, default="")
    status = models.CharField(max_length=16, choices=STATUSES, default=STATUS_REGISTERED)
    idempotency_key = models.UUIDField()
    paid_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "pos_sale_payment"
        ordering = ["paid_at", "id"]
        indexes = [
            models.Index(fields=["shift", "status", "affects_cash_drawer"], name="pos_pay_shift_cash_idx"),
        ]


class PosFiscalEmissionAttempt(models.Model):
    """Intento de emisión/conciliación electrónica para Documento Equivalente POS (tipo 20) o FEV."""

    STATUS_QUEUED = "queued"
    STATUS_SENDING = "sending"
    STATUS_VALIDATED = "validated"
    STATUS_REJECTED = "rejected"
    STATUS_UNCERTAIN = "uncertain"
    STATUS_FAILED = "failed"
    STATUSES = [
        (STATUS_QUEUED, "En cola"),
        (STATUS_SENDING, "Enviando"),
        (STATUS_VALIDATED, "Validado"),
        (STATUS_REJECTED, "Rechazado"),
        (STATUS_UNCERTAIN, "Incierto"),
        (STATUS_FAILED, "Fallido"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey("companies.Company", on_delete=models.CASCADE, related_name="pos_fiscal_attempts")
    environment = models.CharField(max_length=20, default="sandbox")
    sale = models.ForeignKey(PosSale, on_delete=models.CASCADE, related_name="fiscal_attempts")
    document_mode = models.CharField(max_length=24, choices=PosConfig.DOC_MODES, default=PosConfig.DOC_MODE_POS_EQUIVALENT)
    attempt_number = models.PositiveIntegerField(default=1)
    document_uuid = models.UUIDField()
    matias_uuid = models.CharField(max_length=64, blank=True, default="")
    zip_key = models.CharField(max_length=120, blank=True, default="")
    status = models.CharField(max_length=16, choices=STATUSES, default=STATUS_QUEUED)
    http_status = models.PositiveIntegerField(null=True, blank=True)
    provider_code = models.CharField(max_length=80, blank=True, default="")
    message = models.TextField(blank=True, default="")
    payload = models.JSONField(default=dict, blank=True)
    response_data = models.JSONField(default=dict, blank=True)
    simulated = models.BooleanField(default=False)
    simulation_scenario = models.CharField(max_length=40, blank=True, default="")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "pos_fiscal_emission_attempt"
        ordering = ["-attempt_number", "-created_at"]
        constraints = [
            models.UniqueConstraint(fields=["sale", "attempt_number"], name="pos_fis_att_sale_num_uniq"),
        ]


class PosReturn(models.Model):
    """Devolución o nota de ajuste POS/FEV con estados comercial, fiscal, reintegro e inventario separados."""

    OP_FULL_RETURN = "full_return"
    OP_PARTIAL_RETURN = "partial_return"
    OP_DISCOUNT = "discount"
    OP_VOID = "void"
    OP_EXCHANGE = "exchange"
    OP_DEBIT_INCREASE = "debit_increase"
    OPERATIONS = [
        (OP_FULL_RETURN, "Devolución total"),
        (OP_PARTIAL_RETURN, "Devolución parcial"),
        (OP_DISCOUNT, "Descuento posterior"),
        (OP_VOID, "Anulación"),
        (OP_EXCHANGE, "Cambio de producto"),
        (OP_DEBIT_INCREASE, "Ajuste por aumento"),
    ]

    NOTE_CREDIT = "credit"
    NOTE_DEBIT = "debit"
    NOTE_KINDS = [
        (NOTE_CREDIT, "Nota crédito"),
        (NOTE_DEBIT, "Nota débito"),
    ]

    COND_GOOD = "good"
    COND_DAMAGED = "damaged"
    COND_DEFECTIVE = "defective"
    COND_NONE = "none"
    CONDITIONS = [
        (COND_GOOD, "Buen estado"),
        (COND_DAMAGED, "Dañado"),
        (COND_DEFECTIVE, "Defectuoso"),
        (COND_NONE, "Sin devolución física"),
    ]

    REFUND_NONE = "none"
    REFUND_PENDING = "pending"
    REFUND_COMPLETED = "completed"
    REFUND_STATUSES = [
        (REFUND_NONE, "No aplica"),
        (REFUND_PENDING, "Pendiente de reintegro"),
        (REFUND_COMPLETED, "Reintegro realizado"),
    ]

    INV_NONE = "none"
    INV_PENDING = "pending"
    INV_RETURNED = "returned"
    INV_STATUSES = [
        (INV_NONE, "Sin movimiento"),
        (INV_PENDING, "Pendiente de ingreso"),
        (INV_RETURNED, "Ingresado a inventario"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey("companies.Company", on_delete=models.CASCADE, related_name="pos_returns")
    environment = models.CharField(max_length=20, default="sandbox")
    return_number = models.CharField(max_length=40, blank=True, default="", db_index=True)
    original_sale = models.ForeignKey(PosSale, on_delete=models.PROTECT, related_name="returns")
    original_fiscal_number = models.CharField(max_length=40, blank=True, default="")
    original_cude = models.CharField(max_length=128, blank=True, default="")
    establishment = models.ForeignKey(PosEstablishment, on_delete=models.PROTECT, related_name="returns")
    register = models.ForeignKey(PosRegister, on_delete=models.PROTECT, related_name="returns")
    shift = models.ForeignKey(PosShift, on_delete=models.PROTECT, related_name="returns")
    original_shift = models.ForeignKey(PosShift, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    cashier = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="pos_returns")
    operation_kind = models.CharField(max_length=24, choices=OPERATIONS, default=OP_PARTIAL_RETURN)
    note_kind = models.CharField(max_length=12, choices=NOTE_KINDS, default=NOTE_CREDIT)
    reason_code = models.CharField(max_length=20, default="1")
    reason_label = models.CharField(max_length=160, blank=True, default="")
    notes = models.CharField(max_length=255, blank=True, default="")
    return_to_inventory = models.BooleanField(default=True)
    item_condition = models.CharField(max_length=16, choices=CONDITIONS, default=COND_GOOD)
    target_location = models.ForeignKey(
        "inventory.StorageLocation", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    inventory_movement = models.ForeignKey(
        "inventory.StockMovement", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    electronic_note = models.ForeignKey(
        "invoicing.ElectronicNote", on_delete=models.SET_NULL, null=True, blank=True, related_name="pos_returns"
    )
    document_uuid = models.UUIDField(default=uuid.uuid4, db_index=True)
    fiscal_number = models.CharField(max_length=40, blank=True, default="")
    cude = models.CharField(max_length=128, blank=True, default="")
    qr_url = models.TextField(blank=True, default="")
    last_fiscal_error = models.TextField(blank=True, default="")
    commercial_status = models.CharField(max_length=20, default="confirmed")
    fiscal_status = models.CharField(max_length=20, choices=PosSale.FISCAL_STATUSES, default=PosSale.FISCAL_PROCESSING)
    refund_status = models.CharField(max_length=20, choices=REFUND_STATUSES, default=REFUND_NONE)
    inventory_status = models.CharField(max_length=20, choices=INV_STATUSES, default=INV_NONE)
    subtotal_net = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    tax_total = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    total = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    refunded_total = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    quota_balance = models.ForeignKey(
        "billing.SubscriptionModuleBalance", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    quota_state = models.CharField(max_length=20, default="none")
    idempotency_key = models.UUIDField()
    confirmed_at = models.DateTimeField(null=True, blank=True)
    fiscal_validated_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "pos_return"
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(fields=["company", "idempotency_key"], name="pos_ret_comp_idem_uniq"),
        ]
        indexes = [
            models.Index(fields=["company", "environment", "fiscal_status"], name="pos_ret_comp_env_fis_idx"),
        ]


class PosReturnLine(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    pos_return = models.ForeignKey(PosReturn, on_delete=models.CASCADE, related_name="lines")
    original_line = models.ForeignKey(PosSaleLine, on_delete=models.PROTECT, related_name="return_lines")
    product = models.ForeignKey("inventory.Product", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    variant = models.ForeignKey(
        "inventory.ProductVariant", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    product_name = models.CharField(max_length=200)
    variant_sku = models.CharField(max_length=60, blank=True, default="")
    unit_code = models.CharField(max_length=40, blank=True, default="")
    unit_name = models.CharField(max_length=80, blank=True, default="")
    quantity = models.DecimalField(max_digits=18, decimal_places=3)
    unit_price = models.DecimalField(max_digits=18, decimal_places=4)
    net_amount = models.DecimalField(max_digits=18, decimal_places=2)
    tax_amount = models.DecimalField(max_digits=18, decimal_places=2)
    total = models.DecimalField(max_digits=18, decimal_places=2)
    taxes_snapshot = models.JSONField(default=list, blank=True)
    position = models.PositiveIntegerField(default=0)

    class Meta:
        db_table = "pos_return_line"
        ordering = ["position", "id"]


class PosRefund(models.Model):
    STATUS_PENDING = "pending"
    STATUS_COMPLETED = "completed"
    STATUS_REVERSED = "reversed"
    STATUSES = [
        (STATUS_PENDING, "Pendiente"),
        (STATUS_COMPLETED, "Realizado"),
        (STATUS_REVERSED, "Reversado"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey("companies.Company", on_delete=models.CASCADE, related_name="pos_refunds")
    environment = models.CharField(max_length=20, default="sandbox")
    pos_return = models.ForeignKey(PosReturn, on_delete=models.CASCADE, related_name="refunds")
    register = models.ForeignKey(PosRegister, on_delete=models.PROTECT, related_name="refunds")
    shift = models.ForeignKey(PosShift, on_delete=models.PROTECT, related_name="refunds")
    cashier = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="pos_refunds")
    payment_method = models.ForeignKey(PosPaymentMethod, on_delete=models.PROTECT, related_name="refunds")
    payment_method_name = models.CharField(max_length=80)
    category = models.CharField(max_length=16, default=PosPaymentMethod.CATEGORY_CASH)
    affects_cash_drawer = models.BooleanField(default=False)
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    reference = models.CharField(max_length=120, blank=True, default="")
    status = models.CharField(max_length=16, choices=STATUSES, default=STATUS_COMPLETED)
    idempotency_key = models.UUIDField()
    refunded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "pos_refund"
        ordering = ["refunded_at", "id"]
        indexes = [
            models.Index(fields=["shift", "status", "affects_cash_drawer"], name="pos_ref_shift_cash_idx"),
        ]


class PosReturnFiscalAttempt(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey("companies.Company", on_delete=models.CASCADE, related_name="pos_return_fiscal_attempts")
    environment = models.CharField(max_length=20, default="sandbox")
    pos_return = models.ForeignKey(PosReturn, on_delete=models.CASCADE, related_name="fiscal_attempts")
    note_kind = models.CharField(max_length=12, choices=PosReturn.NOTE_KINDS, default=PosReturn.NOTE_CREDIT)
    attempt_number = models.PositiveIntegerField(default=1)
    document_uuid = models.UUIDField()
    matias_uuid = models.CharField(max_length=64, blank=True, default="")
    zip_key = models.CharField(max_length=120, blank=True, default="")
    status = models.CharField(max_length=16, choices=PosFiscalEmissionAttempt.STATUSES, default=PosFiscalEmissionAttempt.STATUS_QUEUED)
    http_status = models.PositiveIntegerField(null=True, blank=True)
    provider_code = models.CharField(max_length=80, blank=True, default="")
    message = models.TextField(blank=True, default="")
    payload = models.JSONField(default=dict, blank=True)
    response_data = models.JSONField(default=dict, blank=True)
    simulated = models.BooleanField(default=False)
    simulation_scenario = models.CharField(max_length=40, blank=True, default="")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "pos_return_fiscal_attempt"
        ordering = ["-attempt_number", "-created_at"]
        constraints = [
            models.UniqueConstraint(fields=["pos_return", "attempt_number"], name="pos_ret_fis_att_num_uniq"),
        ]
