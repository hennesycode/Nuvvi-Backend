import uuid
from decimal import Decimal

from django.db import models


class SalesInvoice(models.Model):
    """Borrador de factura de venta. No emite, no numera y no mueve inventario."""

    STATUS_DRAFT = "draft"
    STATUS_PREPARED = "prepared"
    STATUS_SENDING = "sending"
    STATUS_PENDING = "pending"
    STATUS_VALIDATED = "validated"
    STATUS_REJECTED = "rejected"
    STATUS_UNCERTAIN = "uncertain"
    STATUSES = [
        (STATUS_DRAFT, "Borrador"),
        (STATUS_PREPARED, "Preparada"),
        (STATUS_SENDING, "Enviando"),
        (STATUS_PENDING, "Pendiente DIAN"),
        (STATUS_VALIDATED, "Validada"),
        (STATUS_REJECTED, "Rechazada"),
        (STATUS_UNCERTAIN, "Estado incierto"),
    ]

    PAYMENT_CASH = "cash"
    PAYMENT_CREDIT = "credit"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey("companies.Company", on_delete=models.PROTECT, related_name="sales_invoices")
    customer = models.ForeignKey(
        "contacts.CommercialContact", on_delete=models.SET_NULL, null=True, blank=True, related_name="sales_invoices"
    )
    customer_name = models.CharField(max_length=255)
    customer_dni = models.CharField(max_length=30)
    customer_snapshot = models.JSONField(default=dict, blank=True)
    environment = models.CharField(max_length=20, default="sandbox")
    status = models.CharField(max_length=20, choices=STATUSES, default=STATUS_DRAFT)
    warehouse = models.ForeignKey(
        "inventory.Warehouse", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    location = models.ForeignKey(
        "inventory.StorageLocation", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    notes = models.TextField(blank=True, default="")
    payment_terms = models.CharField(
        max_length=10,
        choices=[(PAYMENT_CASH, "Contado"), (PAYMENT_CREDIT, "Crédito")],
        default=PAYMENT_CASH,
    )
    credit_due_date = models.DateField(null=True, blank=True)
    credit_days = models.PositiveIntegerField(null=True, blank=True)
    global_discount_type = models.CharField(
        max_length=10,
        choices=[("percent", "Porcentaje"), ("amount", "Valor")],
        blank=True,
        default="",
    )
    global_discount_value = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal("0.0000"))
    global_discount_total = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    subtotal_gross = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    line_discount_total = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    subtotal_net = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    tax_total = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    total = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    currency = models.CharField(max_length=3, default="COP")
    prefix = models.CharField(max_length=20, null=True, blank=True)
    number = models.CharField(max_length=40, null=True, blank=True)
    document_uuid = models.UUIDField(null=True, blank=True)
    client_uuid = models.UUIDField(null=True, blank=True)
    fiscal_number = models.CharField(max_length=60, blank=True, default="")
    cufe = models.CharField(max_length=160, blank=True, default="")
    inventory_state = models.CharField(max_length=20, blank=True, default="")
    quota_state = models.CharField(max_length=20, blank=True, default="")
    quota_balance = models.ForeignKey("billing.SubscriptionModuleBalance", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    inventory_movement = models.ForeignKey("inventory.StockMovement", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    last_error = models.TextField(blank=True, default="")
    sent_at = models.DateTimeField(null=True, blank=True)
    validated_at = models.DateTimeField(null=True, blank=True)
    rejection_reason = models.TextField(blank=True, default="")
    version = models.PositiveIntegerField(default=1)
    issued_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey("accounts.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "invoicing_sales_invoice"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["company", "status", "created_at"], name="invoices_company_status_idx"),
            models.Index(fields=["company", "issued_at"], name="invoices_company_issued_idx"),
            models.Index(fields=["company", "updated_at"], name="invoices_company_updated_idx"),
        ]
        constraints = [
            models.UniqueConstraint(fields=["company", "prefix", "number"], name="invoices_company_number_unique"),
            models.UniqueConstraint(fields=["company", "client_uuid"], name="invoices_company_client_uuid_unique"),
        ]

    def __str__(self):
        return f"{self.prefix or ''}{self.number or 'Borrador'} · {self.customer_name}"

    @property
    def display_number(self):
        if self.prefix or self.number:
            return f"{self.prefix or ''}{self.number or ''}"
        return "Borrador"


class SalesInvoiceLine(models.Model):
    """Snapshot comercial de la línea; los importes son recalculados por el backend."""

    invoice = models.ForeignKey(SalesInvoice, on_delete=models.CASCADE, related_name="lines")
    product = models.ForeignKey("inventory.Product", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    variant = models.ForeignKey(
        "inventory.ProductVariant", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    product_name = models.CharField(max_length=200)
    variant_sku = models.CharField(max_length=60, blank=True, default="")
    variant_label = models.CharField(max_length=255, blank=True, default="")
    description = models.CharField(max_length=255, blank=True, default="")
    unit_code = models.CharField(max_length=50, blank=True, default="")
    unit_name = models.CharField(max_length=80, blank=True, default="")
    tax_behavior = models.CharField(max_length=20, default="taxed")
    quantity = models.DecimalField(max_digits=18, decimal_places=3)
    unit_price = models.DecimalField(max_digits=18, decimal_places=4)
    net_unit_price = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal("0.0000"))
    price_includes_tax = models.BooleanField(default=False)
    gross_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    discount_percent = models.DecimalField(max_digits=9, decimal_places=4, default=Decimal("0.0000"))
    discount_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    global_discount_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    net_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    tax_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    total = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    taxes_snapshot = models.JSONField(default=list, blank=True)
    position = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "invoicing_sales_invoice_line"
        ordering = ["position", "id"]

    def __str__(self):
        return f"{self.product_name} x {self.quantity}"


class SalesInvoiceLineTax(models.Model):
    line = models.ForeignKey(SalesInvoiceLine, on_delete=models.CASCADE, related_name="taxes")
    tax_id = models.CharField(max_length=50)
    code = models.CharField(max_length=20, blank=True, default="")
    name = models.CharField(max_length=120)
    rate = models.DecimalField(max_digits=9, decimal_places=4, default=Decimal("0.0000"))
    kind = models.CharField(max_length=10, default="percent")
    taxable_base = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    position = models.PositiveIntegerField(default=0)

    class Meta:
        db_table = "invoicing_sales_invoice_line_tax"
        ordering = ["position", "id"]


class SalesInvoicePayment(models.Model):
    METHOD_CASH = 1
    METHOD_CREDIT = 2

    invoice = models.ForeignKey(SalesInvoice, on_delete=models.CASCADE, related_name="payments")
    payment_method_id = models.PositiveSmallIntegerField(default=METHOD_CASH)
    means_payment_id = models.PositiveIntegerField(default=10)
    means_payment_name = models.CharField(max_length=120, blank=True, default="")
    value_paid = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    reference = models.CharField(max_length=120, blank=True, default="")
    due_date = models.DateField(null=True, blank=True)
    duration_days = models.PositiveIntegerField(null=True, blank=True)
    position = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "invoicing_sales_invoice_payment"
        ordering = ["position", "id"]

class NumberingRangeSnapshot(models.Model):
    """Caché aislada por empresa de resoluciones/rangos consultados a MATIAS."""

    KIND_RESOLUTIONS = "resolutions"
    KIND_DIAN_RANGES = "dian_ranges"

    company = models.ForeignKey("companies.Company", on_delete=models.CASCADE, related_name="numbering_snapshots")
    environment = models.CharField(max_length=20, default="sandbox")
    document_type = models.PositiveSmallIntegerField(default=7)
    kind = models.CharField(max_length=20, default=KIND_RESOLUTIONS)
    payload = models.JSONField(default=dict, blank=True)
    success = models.BooleanField(default=False)
    error_message = models.TextField(blank=True, default="")
    fetched_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "invoicing_numbering_snapshot"
        ordering = ["-fetched_at"]
        indexes = [models.Index(fields=["company", "kind", "document_type"], name="inv_num_snap_company_kind_idx")]


class InvoiceFiscalPreparation(models.Model):
    """Representación fiscal preparada localmente. No emite ni consume numeración."""

    STATUS_PREPARED = "prepared"
    STATUS_INVALIDATED = "invalidated"
    STATUSES = [
        (STATUS_PREPARED, "Preparada"),
        (STATUS_INVALIDATED, "Invalidada"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    invoice = models.ForeignKey(SalesInvoice, on_delete=models.CASCADE, related_name="preparations")
    company = models.ForeignKey("companies.Company", on_delete=models.PROTECT, related_name="+")
    environment = models.CharField(max_length=20, default="sandbox")
    invoice_version = models.PositiveIntegerField(default=1)
    document_uuid = models.UUIDField()
    resolution_id = models.CharField(max_length=40, blank=True, default="")
    resolution_number = models.CharField(max_length=40)
    prefix = models.CharField(max_length=20, blank=True, default="")
    status = models.CharField(max_length=20, choices=STATUSES, default=STATUS_PREPARED)
    payload_hash = models.CharField(max_length=64)
    payload = models.JSONField(default=dict, blank=True)
    checks = models.JSONField(default=list, blank=True)
    blocking = models.JSONField(default=list, blank=True)
    warnings = models.JSONField(default=list, blank=True)
    totals = models.JSONField(default=dict, blank=True)
    graphic_representation = models.BooleanField(default=True)
    send_email = models.BooleanField(default=False)
    created_by = models.ForeignKey("accounts.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    invalidated_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "invoicing_fiscal_preparation"
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["invoice", "status"], name="inv_fiscal_prep_invoice_idx")]

class StockReservation(models.Model):
    """Reserva temporal de stock para una emisión; no es salida física ni Kardex."""

    STATUS_ACTIVE = "active"
    STATUS_CONSUMED = "consumed"
    STATUS_RELEASED = "released"
    STATUSES = [(STATUS_ACTIVE, "Activa"), (STATUS_CONSUMED, "Consumida"), (STATUS_RELEASED, "Liberada")]

    company = models.ForeignKey("companies.Company", on_delete=models.CASCADE, related_name="stock_reservations")
    invoice = models.ForeignKey(SalesInvoice, on_delete=models.CASCADE, null=True, blank=True, related_name="stock_reservations")
    pos_sale = models.ForeignKey("pos.PosSale", on_delete=models.CASCADE, null=True, blank=True, related_name="stock_reservations")
    variant = models.ForeignKey("inventory.ProductVariant", on_delete=models.PROTECT, related_name="+")
    location = models.ForeignKey("inventory.StorageLocation", on_delete=models.PROTECT, related_name="+")
    quantity = models.DecimalField(max_digits=18, decimal_places=3)
    status = models.CharField(max_length=12, choices=STATUSES, default=STATUS_ACTIVE)
    emission_ref = models.UUIDField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    consumed_at = models.DateTimeField(null=True, blank=True)
    released_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "invoicing_stock_reservation"
        constraints = [
            models.UniqueConstraint(fields=["invoice", "variant", "location"], name="inv_reservation_unique_line"),
            models.UniqueConstraint(fields=["pos_sale", "variant", "location"], name="pos_reservation_unique_line"),
        ]
        indexes = [models.Index(fields=["company", "status", "location"], name="inv_res_company_status_idx")]


class InvoiceEmissionAttempt(models.Model):
    STATUS_QUEUED = "queued"
    STATUS_SENDING = "sending"
    STATUS_VALIDATED = "validated"
    STATUS_REJECTED = "rejected"
    STATUS_UNCERTAIN = "uncertain"
    STATUS_FAILED = "failed"
    STATUSES = [
        (STATUS_QUEUED, "En cola"), (STATUS_SENDING, "Enviando"), (STATUS_VALIDATED, "Validado"),
        (STATUS_REJECTED, "Rechazado"), (STATUS_UNCERTAIN, "Incierto"), (STATUS_FAILED, "Fallido"),
    ]

    invoice = models.ForeignKey(SalesInvoice, on_delete=models.CASCADE, related_name="emission_attempts")
    company = models.ForeignKey("companies.Company", on_delete=models.PROTECT, related_name="+")
    environment = models.CharField(max_length=20, default="sandbox")
    preparation = models.ForeignKey(InvoiceFiscalPreparation, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    document_uuid = models.UUIDField()
    matias_uuid = models.CharField(max_length=120, blank=True, default="")
    fiscal_number = models.CharField(max_length=60, blank=True, default="")
    status = models.CharField(max_length=16, choices=STATUSES, default=STATUS_QUEUED)
    attempt_number = models.PositiveIntegerField(default=1)
    simulated = models.BooleanField(default=False)
    simulation_scenario = models.CharField(max_length=20, blank=True, default="")
    http_status = models.PositiveIntegerField(null=True, blank=True)
    provider_code = models.CharField(max_length=80, blank=True, default="")
    is_valid = models.BooleanField(null=True, blank=True)
    dian_status_code = models.CharField(max_length=10, blank=True, default="")
    message = models.TextField(blank=True, default="")
    response_summary = models.JSONField(default=dict, blank=True)
    created_by = models.ForeignKey("accounts.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "invoicing_emission_attempt"
        ordering = ["-created_at"]
        constraints = [models.UniqueConstraint(fields=["invoice", "attempt_number"], name="inv_attempt_unique_number")]
        indexes = [models.Index(fields=["company", "status", "created_at"], name="inv_attempt_company_status_idx")]


class InvoiceDocument(models.Model):
    """Metadatos de un archivo fiscal conservado (PDF, XML, adjuntos)."""

    TYPE_PDF = "pdf"
    TYPE_XML = "xml"
    TYPE_APPLICATION_RESPONSE = "application_response"
    TYPE_ATTACHED_DOCUMENT = "attached_document"
    TYPE_ZIP = "zip"
    TYPE_OTHER = "other"
    TYPE_CHOICES = [
        (TYPE_PDF, "PDF"),
        (TYPE_XML, "XML firmado"),
        (TYPE_APPLICATION_RESPONSE, "ApplicationResponse"),
        (TYPE_ATTACHED_DOCUMENT, "AttachedDocument"),
        (TYPE_ZIP, "ZIP"),
        (TYPE_OTHER, "Otro"),
    ]

    SOURCE_MATIAS_SANDBOX = "matias_sandbox"
    SOURCE_MATIAS_PRODUCTION = "matias_production"
    SOURCE_SIMULATION = "simulation"
    SOURCE_LOCAL = "local"
    SOURCE_CHOICES = [
        (SOURCE_MATIAS_SANDBOX, "MATIAS Sandbox"),
        (SOURCE_MATIAS_PRODUCTION, "MATIAS Producción"),
        (SOURCE_SIMULATION, "Simulación local"),
        (SOURCE_LOCAL, "Local"),
    ]

    STATUS_PENDING = "pending"
    STATUS_AVAILABLE = "available"
    STATUS_FAILED = "failed"
    STATUS_MISSING = "missing"
    STATUS_CHOICES = [
        (STATUS_PENDING, "Pendiente"),
        (STATUS_AVAILABLE, "Disponible"),
        (STATUS_FAILED, "Fallido"),
        (STATUS_MISSING, "No disponible"),
    ]

    INTEGRITY_PENDING = "pending"
    INTEGRITY_OK = "ok"
    INTEGRITY_FAILED = "failed"
    INTEGRITY_CHOICES = [
        (INTEGRITY_PENDING, "Pendiente"),
        (INTEGRITY_OK, "Íntegro"),
        (INTEGRITY_FAILED, "Fallido"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey("companies.Company", on_delete=models.PROTECT, related_name="invoice_documents")
    environment = models.CharField(max_length=20, default="sandbox")
    invoice = models.ForeignKey(SalesInvoice, on_delete=models.CASCADE, related_name="documents")
    document_type = models.CharField(max_length=30, choices=TYPE_CHOICES)
    source = models.CharField(max_length=30, choices=SOURCE_CHOICES, default=SOURCE_MATIAS_SANDBOX)
    provider_identifier = models.CharField(max_length=160, blank=True, default="")
    name = models.CharField(max_length=255, blank=True, default="")
    mime_type = models.CharField(max_length=120, blank=True, default="")
    size_bytes = models.BigIntegerField(default=0)
    sha256 = models.CharField(max_length=64, blank=True, default="")
    storage_key = models.CharField(max_length=500, blank=True, default="")
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default=STATUS_PENDING)
    version = models.PositiveIntegerField(default=1)
    template_id = models.CharField(max_length=80, blank=True, default="")
    integrity_status = models.CharField(max_length=16, choices=INTEGRITY_CHOICES, default=INTEGRITY_PENDING)
    error = models.TextField(blank=True, default="")
    retrieved_at = models.DateTimeField(null=True, blank=True)
    verified_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "invoicing_invoice_document"
        ordering = ["document_type", "-version", "-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["company", "environment", "invoice", "document_type", "version"],
                name="inv_document_unique_version",
            )
        ]
        indexes = [
            models.Index(fields=["company", "environment", "invoice"], name="inv_doc_company_inv_idx"),
            models.Index(fields=["company", "status", "created_at"], name="inv_doc_company_status_idx"),
        ]

    def __str__(self):
        return f"{self.invoice_id} · {self.document_type} v{self.version}"


class InvoiceEmailDelivery(models.Model):
    """Historial de envíos de la factura por correo (intención y resultado)."""

    STATUS_PENDING = "pending"
    STATUS_REQUESTED = "requested"
    STATUS_SENT = "sent"
    STATUS_FAILED = "failed"
    STATUS_BOUNCED = "bounced"
    STATUS_UNCERTAIN = "uncertain"
    STATUS_CHOICES = [
        (STATUS_PENDING, "Pendiente"),
        (STATUS_REQUESTED, "Solicitado"),
        (STATUS_SENT, "Enviado"),
        (STATUS_FAILED, "Fallido"),
        (STATUS_BOUNCED, "Rebotado"),
        (STATUS_UNCERTAIN, "Incierto"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey("companies.Company", on_delete=models.PROTECT, related_name="invoice_email_deliveries")
    environment = models.CharField(max_length=20, default="sandbox")
    invoice = models.ForeignKey(SalesInvoice, on_delete=models.CASCADE, related_name="email_deliveries")
    recipients = models.JSONField(default=list, blank=True)
    attempt = models.PositiveIntegerField(default=1)
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default=STATUS_PENDING)
    provider_id = models.CharField(max_length=160, blank=True, default="")
    result = models.TextField(blank=True, default="")
    error = models.TextField(blank=True, default="")
    created_by = models.ForeignKey("accounts.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "invoicing_email_delivery"
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(fields=["invoice", "attempt"], name="inv_email_unique_attempt")
        ]
        indexes = [models.Index(fields=["company", "status", "created_at"], name="inv_email_company_status_idx")]

    def __str__(self):
        return f"{self.invoice_id} · intento {self.attempt} · {self.status}"


class EmailBrandingConfig(models.Model):
    """Configuración global de marca blanca de NUVVI por ambiente y tipo de correo."""

    ENVIRONMENT_SANDBOX = "sandbox"
    ENVIRONMENT_PRODUCTION = "production"
    ENVIRONMENT_CHOICES = [
        (ENVIRONMENT_SANDBOX, "Sandbox"),
        (ENVIRONMENT_PRODUCTION, "Producción"),
    ]
    TYPE_INVOICE = "INVOICE"
    TYPE_EVENT = "EVENT"
    TYPE_CUSTOM = "CUSTOM"
    TYPE_CHOICES = [
        (TYPE_INVOICE, "Factura"),
        (TYPE_EVENT, "Evento"),
        (TYPE_CUSTOM, "Personalizado"),
    ]

    environment = models.CharField(max_length=20, choices=ENVIRONMENT_CHOICES, default=ENVIRONMENT_SANDBOX)
    email_type = models.CharField(max_length=20, choices=TYPE_CHOICES, default=TYPE_INVOICE)
    configuration = models.JSONField(default=dict, blank=True)
    logo_asset_id = models.CharField(max_length=80, blank=True, default="")
    logo_url = models.CharField(max_length=500, blank=True, default="")
    is_active = models.BooleanField(default=False)
    last_synced_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True, default="")
    updated_by = models.ForeignKey("accounts.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "invoicing_email_branding"
        constraints = [
            models.UniqueConstraint(fields=["environment", "email_type"], name="inv_branding_unique_env_type")
        ]

    def __str__(self):
        return f"{self.environment} · {self.email_type}"


class InvoiceVisualConfig(models.Model):
    """Identidad visual aplicable a nuevas representaciones gráficas por empresa."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey("companies.Company", on_delete=models.CASCADE, related_name="invoice_visual_configs")
    environment = models.CharField(max_length=20, default="sandbox")
    template_id = models.CharField(max_length=80, blank=True, default="")
    template_name = models.CharField(max_length=160, blank=True, default="")
    logo_asset = models.ForeignKey("media.MediaAsset", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    logo_storage_key = models.CharField(max_length=500, blank=True, default="")
    logo_url = models.CharField(max_length=500, blank=True, default="")
    logo_sha256 = models.CharField(max_length=64, blank=True, default="")
    logo_synced_sha256 = models.CharField(max_length=64, blank=True, default="")
    logo_sync_status = models.CharField(max_length=20, blank=True, default="pending")
    logo_remote_ref = models.CharField(max_length=500, blank=True, default="")
    logo_synced_at = models.DateTimeField(null=True, blank=True)
    logo_sync_error = models.TextField(blank=True, default="")
    colors = models.JSONField(default=dict, blank=True)
    template_config = models.JSONField(default=dict, blank=True)
    synced_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True, default="")
    updated_by = models.ForeignKey("accounts.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "invoicing_visual_config"
        constraints = [
            models.UniqueConstraint(fields=["company", "environment"], name="inv_visual_unique_company_env")
        ]

    def __str__(self):
        return f"{self.company_id} · {self.environment} · {self.template_name or 'sin plantilla'}"


class ElectronicNote(models.Model):
    """Nota Crédito (91) o Nota Débito (92) electrónica vinculada a una SalesInvoice validada."""

    TYPE_CREDIT = "credit"
    TYPE_DEBIT = "debit"
    TYPE_CHOICES = [
        (TYPE_CREDIT, "Nota crédito"),
        (TYPE_DEBIT, "Nota débito"),
    ]

    ADJUSTMENT_FULL_CANCELLATION = "full_cancellation"
    ADJUSTMENT_RETURN = "return"
    ADJUSTMENT_DISCOUNT = "discount"
    ADJUSTMENT_PRICE_ADJUSTMENT = "price_adjustment"
    ADJUSTMENT_DEBIT_VALUE = "debit_value"
    ADJUSTMENT_CHOICES = [
        (ADJUSTMENT_FULL_CANCELLATION, "Anulación total"),
        (ADJUSTMENT_RETURN, "Devolución"),
        (ADJUSTMENT_DISCOUNT, "Descuento posterior"),
        (ADJUSTMENT_PRICE_ADJUSTMENT, "Ajuste de precio"),
        (ADJUSTMENT_DEBIT_VALUE, "Cargo / diferencia de valor"),
    ]

    STATUS_DRAFT = "draft"
    STATUS_PREPARED = "prepared"
    STATUS_SENDING = "sending"
    STATUS_PENDING = "pending"
    STATUS_VALIDATED = "validated"
    STATUS_REJECTED = "rejected"
    STATUS_UNCERTAIN = "uncertain"
    STATUS_CHOICES = [
        (STATUS_DRAFT, "Borrador"),
        (STATUS_PREPARED, "Preparada"),
        (STATUS_SENDING, "Enviando"),
        (STATUS_PENDING, "Pendiente"),
        (STATUS_VALIDATED, "Validada"),
        (STATUS_REJECTED, "Rechazada"),
        (STATUS_UNCERTAIN, "Incierta"),
    ]

    INVENTORY_NA = "not_applicable"
    INVENTORY_PENDING = "pending"
    INVENTORY_CONFIRMED = "confirmed"
    INVENTORY_FAILED = "failed"
    INVENTORY_CHOICES = [
        (INVENTORY_NA, "No aplica"),
        (INVENTORY_PENDING, "Pendiente de recepción"),
        (INVENTORY_CONFIRMED, "Confirmado"),
        (INVENTORY_FAILED, "Error de inventario"),
    ]

    QUOTA_NONE = "none"
    QUOTA_RESERVED = "reserved"
    QUOTA_CONSUMED = "consumed"
    QUOTA_RELEASED = "released"
    QUOTA_CHOICES = [
        (QUOTA_NONE, "Sin reserva"),
        (QUOTA_RESERVED, "Reservado"),
        (QUOTA_CONSUMED, "Consumido"),
        (QUOTA_RELEASED, "Liberado"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey("companies.Company", on_delete=models.CASCADE, related_name="electronic_notes")
    environment = models.CharField(max_length=20, default="sandbox")
    note_type = models.CharField(max_length=16, choices=TYPE_CHOICES)
    adjustment_kind = models.CharField(max_length=32, choices=ADJUSTMENT_CHOICES, default=ADJUSTMENT_RETURN)
    source_invoice = models.ForeignKey(SalesInvoice, on_delete=models.PROTECT, related_name="electronic_notes")
    source_invoice_number = models.CharField(max_length=60, blank=True, default="")
    source_invoice_prefix = models.CharField(max_length=20, blank=True, default="")
    source_invoice_date = models.DateField(null=True, blank=True)
    source_invoice_cufe = models.CharField(max_length=128, blank=True, default="")

    customer = models.ForeignKey("contacts.CommercialContact", on_delete=models.SET_NULL, null=True, blank=True, related_name="electronic_notes")
    customer_name = models.CharField(max_length=200, blank=True, default="")
    customer_dni = models.CharField(max_length=40, blank=True, default="")
    customer_snapshot = models.JSONField(default=dict, blank=True)

    correction_code = models.CharField(max_length=16, blank=True, default="")
    correction_name = models.CharField(max_length=200, blank=True, default="")
    operation_type_id = models.PositiveIntegerField(default=12)
    notes = models.TextField(blank=True, default="")

    physical_return = models.BooleanField(default=False)
    location = models.ForeignKey("inventory.StorageLocation", on_delete=models.SET_NULL, null=True, blank=True, related_name="electronic_notes")
    inventory_received = models.BooleanField(default=False)
    inventory_movement_id = models.UUIDField(null=True, blank=True)
    inventory_state = models.CharField(max_length=24, choices=INVENTORY_CHOICES, default=INVENTORY_NA)

    currency = models.CharField(max_length=10, default="COP")
    subtotal_gross = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    line_discount_total = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    global_discount_total = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    subtotal_net = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    tax_total = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    withholding_total = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    total = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_DRAFT)
    prefix = models.CharField(max_length=20, blank=True, default="")
    number = models.PositiveIntegerField(null=True, blank=True)
    fiscal_number = models.CharField(max_length=60, blank=True, default="")
    cude = models.CharField(max_length=128, blank=True, default="")
    client_uuid = models.UUIDField(default=uuid.uuid4, editable=False)
    matias_uuid = models.CharField(max_length=80, blank=True, default="")
    zip_key = models.CharField(max_length=80, blank=True, default="")
    track_id = models.CharField(max_length=80, blank=True, default="")
    quota_state = models.CharField(max_length=20, choices=QUOTA_CHOICES, default=QUOTA_NONE)
    last_error = models.TextField(blank=True, default="")
    rejection_reason = models.TextField(blank=True, default="")

    version = models.PositiveIntegerField(default=1)
    created_by = models.ForeignKey("accounts.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="created_electronic_notes")
    issued_at = models.DateTimeField(null=True, blank=True)
    validated_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "invoicing_electronic_note"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["company", "environment", "note_type", "status"], name="inv_note_co_env_type_st_idx"),
            models.Index(fields=["source_invoice", "status"], name="inv_note_src_status_idx"),
            models.Index(fields=["company", "fiscal_number"], name="inv_note_co_fiscal_idx"),
        ]
        constraints = [
            models.UniqueConstraint(fields=["company", "client_uuid"], name="inv_note_unique_client_uuid"),
        ]

    @property
    def display_number(self):
        return self.fiscal_number or (f"{self.prefix}{self.number}" if self.number else "Borrador")

    def __str__(self):
        return f"{self.get_note_type_display()} {self.display_number} ({self.source_invoice_number})"


class ElectronicNoteLine(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    note = models.ForeignKey(ElectronicNote, on_delete=models.CASCADE, related_name="lines")
    source_line = models.ForeignKey(SalesInvoiceLine, on_delete=models.SET_NULL, null=True, blank=True, related_name="note_lines")
    position = models.PositiveIntegerField(default=0)
    variant = models.ForeignKey("inventory.ProductVariant", on_delete=models.SET_NULL, null=True, blank=True, related_name="electronic_note_lines")
    product = models.ForeignKey("inventory.Product", on_delete=models.SET_NULL, null=True, blank=True, related_name="electronic_note_lines")
    product_name = models.CharField(max_length=255)
    variant_sku = models.CharField(max_length=120, blank=True, default="")
    description = models.TextField(blank=True, default="")
    unit_id = models.CharField(max_length=40, blank=True, default="")
    unit_code = models.CharField(max_length=40, blank=True, default="")
    unit_name = models.CharField(max_length=80, blank=True, default="")
    quantity = models.DecimalField(max_digits=18, decimal_places=3, default=Decimal("1.000"))
    unit_price = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal("0.0000"))
    net_unit_price = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal("0.0000"))
    price_includes_tax = models.BooleanField(default=False)
    discount_type = models.CharField(max_length=16, blank=True, default="")
    discount_value = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal("0.0000"))
    discount_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    global_discount_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    subtotal = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    tax_total = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    total = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))

    class Meta:
        db_table = "invoicing_electronic_note_line"
        ordering = ["position", "id"]

    @property
    def gross_amount(self):
        return (self.subtotal or Decimal("0.00")) + (self.discount_amount or Decimal("0.00"))

    @property
    def net_amount(self):
        return self.subtotal or Decimal("0.00")

    @property
    def tax_amount(self):
        return self.tax_total or Decimal("0.00")


class ElectronicNoteLineTax(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    line = models.ForeignKey(ElectronicNoteLine, on_delete=models.CASCADE, related_name="taxes")
    tax_id = models.CharField(max_length=40)
    code = models.CharField(max_length=40, blank=True, default="")
    name = models.CharField(max_length=120, blank=True, default="")
    kind = models.CharField(max_length=16, default="percent")
    rate = models.DecimalField(max_digits=12, decimal_places=4, default=Decimal("0.0000"))
    taxable_base = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))

    class Meta:
        db_table = "invoicing_electronic_note_line_tax"


class ElectronicNoteEmissionAttempt(models.Model):
    STATUS_QUEUED = "queued"
    STATUS_SENDING = "sending"
    STATUS_VALIDATED = "validated"
    STATUS_REJECTED = "rejected"
    STATUS_UNCERTAIN = "uncertain"
    STATUS_FAILED = "failed"
    STATUS_CHOICES = [
        (STATUS_QUEUED, "En cola"),
        (STATUS_SENDING, "Enviando"),
        (STATUS_VALIDATED, "Validada"),
        (STATUS_REJECTED, "Rechazada"),
        (STATUS_UNCERTAIN, "Incierta"),
        (STATUS_FAILED, "Fallida"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey("companies.Company", on_delete=models.CASCADE, related_name="note_emission_attempts")
    environment = models.CharField(max_length=20, default="sandbox")
    note = models.ForeignKey(ElectronicNote, on_delete=models.CASCADE, related_name="emission_attempts")
    attempt_number = models.PositiveIntegerField(default=1)
    idempotency_key = models.UUIDField(default=uuid.uuid4, editable=False)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_QUEUED)
    matias_uuid = models.CharField(max_length=80, blank=True, default="")
    zip_key = models.CharField(max_length=80, blank=True, default="")
    fiscal_number = models.CharField(max_length=60, blank=True, default="")
    cude = models.CharField(max_length=128, blank=True, default="")
    request_payload = models.JSONField(default=dict, blank=True)
    response_summary = models.JSONField(default=dict, blank=True)
    message = models.TextField(blank=True, default="")
    simulated = models.BooleanField(default=False)
    created_by = models.ForeignKey("accounts.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "invoicing_electronic_note_attempt"
        ordering = ["-attempt_number", "-created_at"]
        constraints = [
            models.UniqueConstraint(fields=["note", "attempt_number"], name="inv_note_attempt_unique_num"),
            models.UniqueConstraint(fields=["company", "idempotency_key"], name="inv_note_attempt_unique_idem"),
        ]


class ElectronicNoteDocument(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey("companies.Company", on_delete=models.CASCADE, related_name="note_documents")
    environment = models.CharField(max_length=20, default="sandbox")
    note = models.ForeignKey(ElectronicNote, on_delete=models.CASCADE, related_name="documents")
    document_type = models.CharField(max_length=32, choices=InvoiceDocument.TYPE_CHOICES)
    status = models.CharField(max_length=20, choices=InvoiceDocument.STATUS_CHOICES, default=InvoiceDocument.STATUS_PENDING)
    source = models.CharField(max_length=32, choices=InvoiceDocument.SOURCE_CHOICES, default=InvoiceDocument.SOURCE_LOCAL)
    version = models.PositiveIntegerField(default=1)
    storage_key = models.CharField(max_length=500, blank=True, default="")
    name = models.CharField(max_length=255, blank=True, default="")
    mime_type = models.CharField(max_length=120, blank=True, default="application/octet-stream")
    size_bytes = models.PositiveIntegerField(default=0)
    sha256 = models.CharField(max_length=64, blank=True, default="")
    provider_identifier = models.CharField(max_length=160, blank=True, default="")
    integrity_status = models.CharField(max_length=20, default=InvoiceDocument.INTEGRITY_PENDING)
    verified_at = models.DateTimeField(null=True, blank=True)
    error = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "invoicing_electronic_note_document"
        ordering = ["-version", "-created_at"]
        indexes = [
            models.Index(fields=["note", "document_type", "status"], name="inv_note_doc_type_st_idx"),
        ]


class ElectronicNoteEmailDelivery(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey("companies.Company", on_delete=models.CASCADE, related_name="note_email_deliveries")
    environment = models.CharField(max_length=20, default="sandbox")
    note = models.ForeignKey(ElectronicNote, on_delete=models.CASCADE, related_name="email_deliveries")
    recipients = models.JSONField(default=list, blank=True)
    attempt = models.PositiveIntegerField(default=1)
    status = models.CharField(max_length=20, choices=InvoiceEmailDelivery.STATUS_CHOICES, default=InvoiceEmailDelivery.STATUS_PENDING)
    provider_message_id = models.CharField(max_length=200, blank=True, default="")
    error = models.TextField(blank=True, default="")
    sent_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey("accounts.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "invoicing_electronic_note_email_delivery"
        ordering = ["-attempt", "-created_at"]


class FiscalServiceState(models.Model):
    SERVICE_DIAN = "dian"
    SERVICE_MATIAS = "matias"
    SERVICE_BREVO = "brevo"
    SERVICE_R2 = "r2"
    SERVICE_CHOICES = [
        (SERVICE_DIAN, "DIAN"),
        (SERVICE_MATIAS, "MATIAS API"),
        (SERVICE_BREVO, "Correo (Brevo)"),
        (SERVICE_R2, "Almacenamiento (R2)"),
    ]

    STATUS_OPERATIONAL = "operational"
    STATUS_DEGRADED = "degraded"
    STATUS_UNSTABLE = "unstable"
    STATUS_OUTAGE = "outage"
    STATUS_RECOVERING = "recovering"
    STATUS_CHOICES = [
        (STATUS_OPERATIONAL, "Operativo"),
        (STATUS_DEGRADED, "Lento / Degradado"),
        (STATUS_UNSTABLE, "Inestable"),
        (STATUS_OUTAGE, "Indisponible / Contingencia"),
        (STATUS_RECOVERING, "Recuperándose"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    service = models.CharField(max_length=24, choices=SERVICE_CHOICES)
    environment = models.CharField(max_length=20, default="sandbox")
    status = models.CharField(max_length=24, choices=STATUS_CHOICES, default=STATUS_OPERATIONAL)
    consecutive_failures = models.PositiveIntegerField(default=0)
    consecutive_successes = models.PositiveIntegerField(default=0)
    last_error_code = models.CharField(max_length=80, blank=True, default="")
    last_error_message = models.TextField(blank=True, default="")
    last_checked_at = models.DateTimeField(null=True, blank=True)
    last_transition_at = models.DateTimeField(null=True, blank=True)
    evidence = models.JSONField(default=dict, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "invoicing_fiscal_service_state"
        unique_together = [("service", "environment")]
        ordering = ["environment", "service"]

    def __str__(self):
        return f"{self.service} ({self.environment}): {self.status}"


class ContingencyIncident(models.Model):
    TYPE_DIAN_OUTAGE = "dian_outage"
    TYPE_DIAN_TIMEOUT = "dian_timeout"
    TYPE_MATIAS_UNAVAILABLE = "matias_unavailable"
    TYPE_CONNECTIVITY = "connectivity"
    TYPE_MANUAL_PAPER = "manual_paper"
    TYPE_OTHER = "other"
    TYPE_CHOICES = [
        (TYPE_DIAN_OUTAGE, "Indisponibilidad DIAN"),
        (TYPE_DIAN_TIMEOUT, "Demora / Timeout DIAN"),
        (TYPE_MATIAS_UNAVAILABLE, "Indisponibilidad MATIAS"),
        (TYPE_CONNECTIVITY, "Conectividad"),
        (TYPE_MANUAL_PAPER, "Contingencia manual / talonario"),
        (TYPE_OTHER, "Otro inconveniente tecnológico"),
    ]

    STATUS_ACTIVE = "active"
    STATUS_RECOVERING = "recovering"
    STATUS_RESOLVED = "resolved"
    STATUS_DISMISSED = "dismissed"
    STATUS_CHOICES = [
        (STATUS_ACTIVE, "Activa"),
        (STATUS_RECOVERING, "En recuperación"),
        (STATUS_RESOLVED, "Resuelta"),
        (STATUS_DISMISSED, "Descartada"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey(
        "companies.Company",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="contingency_incidents",
    )
    environment = models.CharField(max_length=20, default="sandbox")
    service = models.CharField(max_length=24, choices=FiscalServiceState.SERVICE_CHOICES, default=FiscalServiceState.SERVICE_DIAN)
    incident_type = models.CharField(max_length=32, choices=TYPE_CHOICES, default=TYPE_DIAN_TIMEOUT)
    status = models.CharField(max_length=24, choices=STATUS_CHOICES, default=STATUS_ACTIVE)
    title = models.CharField(max_length=180, blank=True, default="")
    reason = models.TextField(blank=True, default="")
    started_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    declared_by = models.ForeignKey("accounts.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    resolved_by = models.ForeignKey("accounts.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    evidence = models.JSONField(default=dict, blank=True)
    total_documents_queued = models.PositiveIntegerField(default=0)
    total_documents_recovered = models.PositiveIntegerField(default=0)

    class Meta:
        db_table = "invoicing_contingency_incident"
        ordering = ["-started_at"]
        indexes = [
            models.Index(fields=["environment", "status"]),
            models.Index(fields=["company", "status"]),
        ]

    def __str__(self):
        scope = self.company.name if self.company_id else "Global"
        return f"{scope} [{self.environment}] {self.incident_type} ({self.status})"


class ContingencyQueueItem(models.Model):
    KIND_INVOICE = "invoice"
    KIND_CREDIT_NOTE = "credit_note"
    KIND_DEBIT_NOTE = "debit_note"
    KIND_RADIAN = "radian"
    KIND_CHOICES = [
        (KIND_INVOICE, "Factura electrónica"),
        (KIND_CREDIT_NOTE, "Nota crédito"),
        (KIND_DEBIT_NOTE, "Nota débito"),
        (KIND_RADIAN, "RADIAN"),
    ]

    STATUS_PENDING_RECONCILIATION = "pending_reconciliation"
    STATUS_QUEUED = "queued"
    STATUS_RETRYING = "retrying"
    STATUS_PROCESSING = "processing"
    STATUS_REGULARIZED = "regularized"
    STATUS_REQUIRES_ATTENTION = "requires_attention"
    STATUS_CANCELLED = "cancelled"
    STATUS_CHOICES = [
        (STATUS_PENDING_RECONCILIATION, "Pendiente de conciliación"),
        (STATUS_QUEUED, "En cola de contingencia"),
        (STATUS_RETRYING, "Reintentando"),
        (STATUS_PROCESSING, "Procesando"),
        (STATUS_REGULARIZED, "Regularizada"),
        (STATUS_REQUIRES_ATTENTION, "Requiere atención"),
        (STATUS_CANCELLED, "Cancelada"),
    ]

    CATEGORY_DIAN_TIMEOUT = "dian_timeout"
    CATEGORY_DIAN_UNAVAILABLE = "dian_unavailable"
    CATEGORY_MATIAS_UNAVAILABLE = "matias_unavailable"
    CATEGORY_NETWORK_ERROR = "network_error"
    CATEGORY_UNCERTAIN_TRANSMISSION = "uncertain_transmission"
    CATEGORY_FISCAL_REJECTED = "fiscal_rejected"
    CATEGORY_CONFIG_ERROR = "config_error"
    CATEGORY_OTHER = "other"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey("companies.Company", on_delete=models.CASCADE, related_name="contingency_queue_items")
    environment = models.CharField(max_length=20, default="sandbox")
    incident = models.ForeignKey(
        ContingencyIncident,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="queue_items",
    )
    document_kind = models.CharField(max_length=20, choices=KIND_CHOICES, default=KIND_INVOICE)
    invoice = models.ForeignKey(SalesInvoice, on_delete=models.CASCADE, null=True, blank=True, related_name="contingency_items")
    note = models.ForeignKey(ElectronicNote, on_delete=models.CASCADE, null=True, blank=True, related_name="contingency_items")
    attempt_id = models.CharField(max_length=64, blank=True, default="")
    idempotency_key = models.CharField(max_length=120, blank=True, default="")
    status = models.CharField(max_length=32, choices=STATUS_CHOICES, default=STATUS_QUEUED)
    priority = models.PositiveSmallIntegerField(default=50)
    failure_category = models.CharField(max_length=40, default=CATEGORY_OTHER)
    last_error_code = models.CharField(max_length=80, blank=True, default="")
    last_error_message = models.TextField(blank=True, default="")
    retry_count = models.PositiveIntegerField(default=0)
    max_retries = models.PositiveIntegerField(default=12)
    next_retry_at = models.DateTimeField(null=True, blank=True)
    deadline_at = models.DateTimeField(null=True, blank=True)
    locked_by = models.CharField(max_length=80, blank=True, default="")
    locked_at = models.DateTimeField(null=True, blank=True)
    last_checked_at = models.DateTimeField(null=True, blank=True)
    regularized_at = models.DateTimeField(null=True, blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "invoicing_contingency_queue_item"
        ordering = ["-priority", "next_retry_at", "created_at"]
        indexes = [
            models.Index(fields=["status", "next_retry_at", "priority"]),
            models.Index(fields=["company", "environment", "status"]),
            models.Index(fields=["deadline_at"]),
        ]

    def __str__(self):
        return f"{self.document_kind} [{self.status}] retry={self.retry_count}"


class PaperContingencyInvoice(models.Model):
    STATUS_REGISTERED = "registered"
    STATUS_LINKED = "linked_to_electronic"
    STATUS_TRANSMITTED = "transmitted"
    STATUS_REJECTED = "rejected"
    STATUS_CHOICES = [
        (STATUS_REGISTERED, "Registrada (talonario)"),
        (STATUS_LINKED, "Vinculada a factura electrónica"),
        (STATUS_TRANSMITTED, "Regularizada ante DIAN"),
        (STATUS_REJECTED, "Rechazada"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey("companies.Company", on_delete=models.CASCADE, related_name="paper_contingency_invoices")
    environment = models.CharField(max_length=20, default="sandbox")
    incident = models.ForeignKey(
        ContingencyIncident,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="paper_invoices",
    )
    contingency_prefix = models.CharField(max_length=16, blank=True, default="")
    contingency_number = models.CharField(max_length=40)
    issued_at = models.DateTimeField()
    reason = models.CharField(max_length=255)
    customer = models.ForeignKey(
        "contacts.CommercialContact",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="paper_contingency_invoices",
    )
    customer_name = models.CharField(max_length=200)
    customer_document = models.CharField(max_length=40, blank=True, default="")
    subtotal = models.DecimalField(max_digits=16, decimal_places=2, default=Decimal("0.00"))
    tax_amount = models.DecimalField(max_digits=16, decimal_places=2, default=Decimal("0.00"))
    total = models.DecimalField(max_digits=16, decimal_places=2, default=Decimal("0.00"))
    currency = models.CharField(max_length=8, default="COP")
    status = models.CharField(max_length=32, choices=STATUS_CHOICES, default=STATUS_REGISTERED)
    electronic_invoice = models.ForeignKey(
        SalesInvoice,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="paper_contingency_sources",
    )
    notes = models.TextField(blank=True, default="")
    metadata = models.JSONField(default=dict, blank=True)
    created_by = models.ForeignKey("accounts.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "invoicing_paper_contingency_invoice"
        ordering = ["-issued_at", "-created_at"]
        unique_together = [("company", "environment", "contingency_prefix", "contingency_number")]


class MatiasWebhookEvent(models.Model):
    STATUS_RECEIVED = "received"
    STATUS_PROCESSED = "processed"
    STATUS_IGNORED = "ignored"
    STATUS_FAILED = "failed"
    STATUS_CHOICES = [
        (STATUS_RECEIVED, "Recibido"),
        (STATUS_PROCESSED, "Procesado"),
        (STATUS_IGNORED, "Ignorado"),
        (STATUS_FAILED, "Error"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    event_id = models.CharField(max_length=120, unique=True)
    event_type = models.CharField(max_length=80, blank=True, default="")
    company = models.ForeignKey(
        "companies.Company",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="matias_webhook_events",
    )
    environment = models.CharField(max_length=20, default="sandbox")
    document_uuid = models.CharField(max_length=80, blank=True, default="")
    signature_valid = models.BooleanField(default=False)
    payload = models.JSONField(default=dict, blank=True)
    headers = models.JSONField(default=dict, blank=True)
    processing_status = models.CharField(max_length=24, choices=STATUS_CHOICES, default=STATUS_RECEIVED)
    error_message = models.TextField(blank=True, default="")
    received_at = models.DateTimeField(auto_now_add=True)
    processed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "invoicing_matias_webhook_event"
        ordering = ["-received_at"]
        indexes = [
            models.Index(fields=["document_uuid", "event_type"]),
            models.Index(fields=["processing_status"]),
        ]


class ContingencyAutomationConfig(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.OneToOneField("companies.Company", on_delete=models.CASCADE, related_name="contingency_config")
    auto_queue_enabled = models.BooleanField(default=True)
    auto_reconcile_enabled = models.BooleanField(default=True)
    auto_transmit_on_recovery = models.BooleanField(default=True)
    queue_paused = models.BooleanField(default=False)
    notify_on_outage = models.BooleanField(default=True)
    notify_on_recovery = models.BooleanField(default=True)
    notify_on_attention = models.BooleanField(default=True)
    notification_emails = models.JSONField(default=list, blank=True)
    max_auto_retries = models.PositiveIntegerField(default=12)
    updated_by = models.ForeignKey("accounts.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "invoicing_contingency_automation_config"


class MatiasWebhookSubscription(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey(
        "companies.Company",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="matias_webhook_subscriptions",
    )
    connection = models.ForeignKey(
        "dian.MatiasConnection",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="webhook_subscriptions",
    )
    environment = models.CharField(max_length=20, default="sandbox")
    matias_webhook_id = models.CharField(max_length=120, blank=True, default="")
    name = models.CharField(max_length=120, default="Webhook NUVVI")
    callback_url = models.URLField(max_length=500, blank=True, default="")
    events = models.JSONField(default=list, blank=True)
    encrypted_secret = models.TextField(blank=True, default="")
    active = models.BooleanField(default=True)
    last_tested_at = models.DateTimeField(null=True, blank=True)
    last_test_status = models.CharField(max_length=32, blank=True, default="")
    last_test_response = models.JSONField(default=dict, blank=True)
    created_by = models.ForeignKey("accounts.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "invoicing_matias_webhook_subscription"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["environment", "active"]),
            models.Index(fields=["company", "environment", "active"]),
        ]

    def __str__(self):
        scope = self.company.legal_name if self.company_id else "Global"
        return f"{scope} [{self.environment}] {self.name}"


class FiscalReviewRequest(models.Model):
    STATUS_REGISTERED = "registered"
    STATUS_PENDING_ASSIGNMENT = "pending_assignment"
    STATUS_IN_REVIEW = "in_review"
    STATUS_NEEDS_INFO = "needs_info"
    STATUS_RESOLVED = "resolved"
    STATUS_CLOSED = "closed"
    STATUS_CHOICES = [
        (STATUS_REGISTERED, "Solicitud registrada"),
        (STATUS_PENDING_ASSIGNMENT, "Pendiente de asignación"),
        (STATUS_IN_REVIEW, "En revisión"),
        (STATUS_NEEDS_INFO, "Requiere información"),
        (STATUS_RESOLVED, "Resuelta"),
        (STATUS_CLOSED, "Cerrada"),
    ]

    PRIORITY_NORMAL = "normal"
    PRIORITY_HIGH = "high"
    PRIORITY_URGENT = "urgent"
    PRIORITY_CHOICES = [
        (PRIORITY_NORMAL, "Normal"),
        (PRIORITY_HIGH, "Alta"),
        (PRIORITY_URGENT, "Urgente"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    reference = models.CharField(max_length=32, unique=True)
    company = models.ForeignKey("companies.Company", on_delete=models.CASCADE, related_name="fiscal_review_requests")
    environment = models.CharField(max_length=20, default="sandbox")
    queue_item = models.ForeignKey(
        ContingencyQueueItem,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="review_requests",
    )
    document_kind = models.CharField(max_length=20, choices=ContingencyQueueItem.KIND_CHOICES, default=ContingencyQueueItem.KIND_INVOICE)
    invoice = models.ForeignKey(SalesInvoice, on_delete=models.CASCADE, null=True, blank=True, related_name="review_requests")
    note = models.ForeignKey(ElectronicNote, on_delete=models.CASCADE, null=True, blank=True, related_name="review_requests")
    radian_document = models.ForeignKey(
        "radian.RadianDocument",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="review_requests",
    )
    problem_code = models.CharField(max_length=80)
    reason = models.TextField()
    diagnostic_snapshot = models.JSONField(default=dict, blank=True)
    priority = models.CharField(max_length=16, choices=PRIORITY_CHOICES, default=PRIORITY_HIGH)
    status = models.CharField(max_length=24, choices=STATUS_CHOICES, default=STATUS_PENDING_ASSIGNMENT)
    requested_by = models.ForeignKey("accounts.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    assigned_to = models.ForeignKey("accounts.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    resolution_notes = models.TextField(blank=True, default="")
    resolution_outcome = models.CharField(max_length=80, blank=True, default="")
    history = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "invoicing_fiscal_review_request"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["status", "priority", "-created_at"]),
            models.Index(fields=["company", "environment", "status"]),
        ]

    def __str__(self):
        return f"{self.reference} ({self.status})"



