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
    invoice = models.ForeignKey(SalesInvoice, on_delete=models.CASCADE, related_name="stock_reservations")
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
        constraints = [models.UniqueConstraint(fields=["invoice", "variant", "location"], name="inv_reservation_unique_line")]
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
