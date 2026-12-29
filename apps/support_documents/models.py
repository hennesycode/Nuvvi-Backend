from __future__ import annotations

import uuid
from decimal import Decimal

from django.conf import settings
from django.db import models


class SupportDocumentConfig(models.Model):
    """Configuración fiscal independiente de Documento Soporte (software type_id=3)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey("companies.Company", on_delete=models.CASCADE, related_name="support_doc_configs")
    environment = models.CharField(max_length=20, default="sandbox")

    # Software MATIAS específico para Documento Soporte (type_id=3)
    software_id = models.CharField(max_length=64, blank=True, default="")
    software_identification = models.CharField(max_length=120, blank=True, default="")
    software_pin_encrypted = models.TextField(blank=True, default="")
    software_type_id = models.PositiveIntegerField(default=3)
    testset_id = models.CharField(max_length=120, blank=True, default="")
    onboarding_stage = models.CharField(max_length=32, default="pending_config")
    last_test_status = models.CharField(max_length=32, blank=True, default="")

    # Resolución Documento Soporte (type_document_id=11)
    ds_remote_id = models.PositiveIntegerField(null=True, blank=True)
    ds_resolution_number = models.CharField(max_length=60, blank=True, default="")
    ds_prefix = models.CharField(max_length=20, blank=True, default="DS")
    ds_range_from = models.PositiveIntegerField(null=True, blank=True)
    ds_range_up = models.PositiveIntegerField(null=True, blank=True)
    ds_date_from = models.DateField(null=True, blank=True)
    ds_date_up = models.DateField(null=True, blank=True)
    ds_active = models.BooleanField(default=False)

    # Numeración interna Nota de Ajuste (type_document_id=15)
    na_remote_id = models.PositiveIntegerField(null=True, blank=True)
    na_resolution_number = models.CharField(max_length=60, blank=True, default="")
    na_prefix = models.CharField(max_length=20, blank=True, default="NAS")
    na_active = models.BooleanField(default=False)

    auto_weekly_emission = models.BooleanField(default=False)
    last_synced_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "support_document_configs"
        constraints = [
            models.UniqueConstraint(fields=["company", "environment"], name="ds_cfg_comp_env_uniq"),
        ]


class SupportDocument(models.Model):
    """Documento Soporte Electrónico en adquisiciones a no obligados a facturar (DIAN 05 / MATIAS 11)."""

    MODE_INDIVIDUAL = "individual"
    MODE_WEEKLY = "weekly_accumulated"
    MODE_CHOICES = [
        (MODE_INDIVIDUAL, "Individual por operación"),
        (MODE_WEEKLY, "Acumulado semanal"),
    ]

    STATUS_DRAFT = "draft"
    STATUS_PENDING = "pending"
    STATUS_PROCESSING = "processing"
    STATUS_VERIFYING = "verifying"
    STATUS_VALIDATED = "validated"
    STATUS_REJECTED = "rejected"
    STATUS_REQUIRES_ATTENTION = "requires_attention"
    STATUS_CHOICES = [
        (STATUS_DRAFT, "Borrador"),
        (STATUS_PENDING, "Pendiente de emisión"),
        (STATUS_PROCESSING, "Procesando"),
        (STATUS_VERIFYING, "Verificando"),
        (STATUS_VALIDATED, "Validado"),
        (STATUS_REJECTED, "Rechazado"),
        (STATUS_REQUIRES_ATTENTION, "Requiere atención"),
    ]

    COMMERCIAL_ACTIVE = "active"
    COMMERCIAL_ADJUSTED = "adjusted"
    COMMERCIAL_CANCELLED = "cancelled"
    COMMERCIAL_CHOICES = [
        (COMMERCIAL_ACTIVE, "Vigente"),
        (COMMERCIAL_ADJUSTED, "Ajustado"),
        (COMMERCIAL_CANCELLED, "Anulado"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey("companies.Company", on_delete=models.PROTECT, related_name="support_documents")
    environment = models.CharField(max_length=20, default="sandbox")
    supplier = models.ForeignKey("suppliers.SupplierProfile", on_delete=models.PROTECT, related_name="support_documents")
    supplier_snapshot = models.JSONField(default=dict, blank=True)

    generation_mode = models.CharField(max_length=24, choices=MODE_CHOICES, default=MODE_INDIVIDUAL)
    operation_type_id = models.PositiveSmallIntegerField(default=9)  # 9=Residente (10), 10=No residente (11)
    operation_date = models.DateField()
    issue_date = models.DateTimeField(null=True, blank=True)
    due_date = models.DateField(null=True, blank=True)

    payment_method = models.CharField(max_length=10, default="cash")  # cash | credit
    payment_means_id = models.PositiveIntegerField(default=10)
    currency = models.CharField(max_length=10, default="COP")
    currency_id = models.PositiveIntegerField(default=272)
    exchange_rate = models.DecimalField(max_digits=18, decimal_places=6, default=Decimal("1.000000"))
    exchange_rate_date = models.DateField(null=True, blank=True)

    subtotal_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    discount_total = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    tax_total = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    retention_total = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    total_fiscal = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    net_commercial_total = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))

    resolution_number = models.CharField(max_length=60, blank=True, default="")
    prefix = models.CharField(max_length=20, blank=True, default="")
    internal_reference = models.CharField(max_length=40, blank=True, default="", db_index=True)
    document_number = models.CharField(max_length=40, blank=True, default="")
    fiscal_number = models.CharField(max_length=60, blank=True, default="")
    is_simulated = models.BooleanField(default=False, db_index=True)
    # Claves únicas reales compatibles con MySQL 8.4 (NULL permitido múltiples veces para borradores/simulados)
    real_folio_key = models.CharField(max_length=160, null=True, blank=True, unique=True)
    real_cuds_key = models.CharField(max_length=220, null=True, blank=True, unique=True)
    document_uuid = models.UUIDField(default=uuid.uuid4, editable=False)
    remote_uuid = models.CharField(max_length=80, blank=True, default="", db_index=True)
    cuds = models.CharField(max_length=160, blank=True, default="", db_index=True)
    qr_url = models.TextField(blank=True, default="")
    qr_data = models.TextField(blank=True, default="")

    status = models.CharField(max_length=24, choices=STATUS_CHOICES, default=STATUS_DRAFT)
    commercial_status = models.CharField(max_length=24, choices=COMMERCIAL_CHOICES, default=COMMERCIAL_ACTIVE)
    last_error = models.TextField(blank=True, default="")
    notes = models.TextField(blank=True, default="")

    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "support_documents"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["company", "environment", "status"], name="ds_comp_env_status_idx"),
            models.Index(fields=["company", "environment", "operation_date"], name="ds_comp_env_opdate_idx"),
            models.Index(fields=["company", "environment", "is_simulated", "fiscal_number"], name="ds_comp_env_sim_fnum_idx"),
        ]


class SupportDocumentLine(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    document = models.ForeignKey(SupportDocument, on_delete=models.CASCADE, related_name="lines")
    line_order = models.PositiveIntegerField(default=1)
    product = models.ForeignKey("inventory.Product", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    variant = models.ForeignKey("inventory.ProductVariant", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    code = models.CharField(max_length=80, blank=True, default="")
    description = models.CharField(max_length=500)
    quantity = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal("1.0000"))
    quantity_unit_id = models.CharField(max_length=20, default="1093")
    unit_name = models.CharField(max_length=40, default="UND")
    unit_price = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal("0.0000"))
    discount_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    line_extension_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    operation_date = models.DateField()
    description_code = models.CharField(max_length=8, default="1")  # 1=Por operación, 2=Acumulado semanal
    tax_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    retention_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))

    class Meta:
        db_table = "support_document_lines"
        ordering = ["line_order"]


class SupportDocumentTax(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    document = models.ForeignKey(SupportDocument, on_delete=models.CASCADE, related_name="taxes")
    line = models.ForeignKey(SupportDocumentLine, on_delete=models.CASCADE, related_name="taxes")
    tax_id = models.CharField(max_length=10, default="1")  # 1=IVA
    percent = models.DecimalField(max_digits=7, decimal_places=2, default=Decimal("0.00"))
    taxable_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    tax_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))

    class Meta:
        db_table = "support_document_taxes"


class SupportDocumentWithholding(models.Model):
    """Retenciones informativas (solo 5=ReteIVA y 6=ReteRenta; nunca 7=ReteICA por DSAY13)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    document = models.ForeignKey(SupportDocument, on_delete=models.CASCADE, related_name="withholdings")
    line = models.ForeignKey(SupportDocumentLine, null=True, blank=True, on_delete=models.CASCADE, related_name="withholdings")
    tax_id = models.CharField(max_length=10)  # 5=ReteIVA | 6=ReteRenta
    percent = models.DecimalField(max_digits=7, decimal_places=2, default=Decimal("0.00"))
    taxable_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    tax_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))

    class Meta:
        db_table = "support_document_withholdings"


class SupportDocumentOperation(models.Model):
    """Operaciones individuales pendientes de agrupación en Documento Soporte acumulado semanal."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey("companies.Company", on_delete=models.CASCADE, related_name="support_operations")
    environment = models.CharField(max_length=20, default="sandbox")
    supplier = models.ForeignKey("suppliers.SupplierProfile", on_delete=models.PROTECT, related_name="operations")
    operation_date = models.DateField()
    fiscal_week = models.CharField(max_length=16)  # YYYY-Www
    deadline_date = models.DateField()
    currency = models.CharField(max_length=10, default="COP")
    description = models.CharField(max_length=500)
    code = models.CharField(max_length=80, blank=True, default="")
    quantity = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal("1.0000"))
    unit_price = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal("0.0000"))
    subtotal_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    tax_percent = models.DecimalField(max_digits=7, decimal_places=2, default=Decimal("0.00"))
    tax_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    retention_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    total_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    status = models.CharField(max_length=24, default="pending")  # pending | grouped | out_of_deadline
    support_document = models.ForeignKey(
        SupportDocument,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="grouped_operations",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "support_document_operations"
        indexes = [
            models.Index(fields=["company", "environment", "status", "fiscal_week"], name="ds_op_week_idx"),
        ]


class SupportDocumentEmissionAttempt(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    document = models.ForeignKey(SupportDocument, on_delete=models.CASCADE, related_name="attempts")
    attempt_number = models.PositiveIntegerField(default=1)
    idempotency_key = models.UUIDField(default=uuid.uuid4)
    status = models.CharField(max_length=24, default="queued")
    http_status = models.PositiveIntegerField(null=True, blank=True)
    payload_hash = models.CharField(max_length=64, blank=True, default="")
    request_payload = models.JSONField(default=dict, blank=True)
    response_payload = models.JSONField(default=dict, blank=True)
    error_code = models.CharField(max_length=64, blank=True, default="")
    error_message = models.TextField(blank=True, default="")
    simulated = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "support_document_emission_attempts"
        ordering = ["-created_at"]


class SupportAdjustmentNote(models.Model):
    """Nota de Ajuste al Documento Soporte Electrónico (DIAN 95 / MATIAS 15)."""

    CORRECTION_FULL_CANCELLATION = "full_cancellation"
    CORRECTION_PARTIAL = "partial_adjustment"
    CORRECTION_SUPPLIER = "supplier_correction"
    CORRECTION_CHOICES = [
        (CORRECTION_FULL_CANCELLATION, "Anulación total"),
        (CORRECTION_PARTIAL, "Ajuste parcial de valores"),
        (CORRECTION_SUPPLIER, "Corrección por proveedor incorrecto"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey("companies.Company", on_delete=models.PROTECT, related_name="support_adjustment_notes")
    environment = models.CharField(max_length=20, default="sandbox")
    source_document = models.ForeignKey(
        SupportDocument,
        on_delete=models.PROTECT,
        related_name="adjustment_notes",
    )
    source_snapshot = models.JSONField(default=dict, blank=True)

    correction_type = models.CharField(max_length=32, choices=CORRECTION_CHOICES, default=CORRECTION_FULL_CANCELLATION)
    discrepancy_response_id = models.CharField(max_length=10, default="11")
    discrepancy_description = models.CharField(max_length=500)
    operation_type_id = models.PositiveSmallIntegerField(default=1)  # Residente ejemplo=1, No residente=10

    prefix = models.CharField(max_length=20, blank=True, default="NAS")
    internal_reference = models.CharField(max_length=40, blank=True, default="", db_index=True)
    document_number = models.CharField(max_length=40, blank=True, default="")
    fiscal_number = models.CharField(max_length=60, blank=True, default="")
    is_simulated = models.BooleanField(default=False, db_index=True)
    real_folio_key = models.CharField(max_length=160, null=True, blank=True, unique=True)
    real_cuds_key = models.CharField(max_length=220, null=True, blank=True, unique=True)
    document_uuid = models.UUIDField(default=uuid.uuid4, editable=False)
    remote_uuid = models.CharField(max_length=80, blank=True, default="", db_index=True)
    cuds = models.CharField(max_length=160, blank=True, default="", db_index=True)

    subtotal_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    tax_total = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    retention_total = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    total_fiscal = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))

    status = models.CharField(max_length=24, default=SupportDocument.STATUS_DRAFT)
    last_error = models.TextField(blank=True, default="")
    notes = models.TextField(blank=True, default="")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "support_adjustment_notes"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["company", "environment", "status"], name="ds_na_comp_env_status_idx"),
            models.Index(fields=["company", "environment", "is_simulated", "fiscal_number"], name="ds_na_comp_env_sim_fnum_idx"),
        ]


class SupportAdjustmentNoteLine(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    note = models.ForeignKey(SupportAdjustmentNote, on_delete=models.CASCADE, related_name="lines")
    source_line = models.ForeignKey(SupportDocumentLine, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    code = models.CharField(max_length=80, blank=True, default="")
    description = models.CharField(max_length=500)
    quantity = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal("1.0000"))
    unit_price = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal("0.0000"))
    line_extension_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    tax_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    retention_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    operation_date = models.DateField()

    class Meta:
        db_table = "support_adjustment_note_lines"


class SupportAdjustmentNoteEmissionAttempt(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    note = models.ForeignKey(SupportAdjustmentNote, on_delete=models.CASCADE, related_name="attempts")
    attempt_number = models.PositiveIntegerField(default=1)
    idempotency_key = models.UUIDField(default=uuid.uuid4)
    status = models.CharField(max_length=24, default="queued")
    http_status = models.PositiveIntegerField(null=True, blank=True)
    request_payload = models.JSONField(default=dict, blank=True)
    response_payload = models.JSONField(default=dict, blank=True)
    error_code = models.CharField(max_length=64, blank=True, default="")
    error_message = models.TextField(blank=True, default="")
    simulated = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "support_adjustment_note_attempts"
        ordering = ["-created_at"]


class SupportDocumentFile(models.Model):
    """Metadatos de archivos fiscales de Documento Soporte y Notas de Ajuste en R2 privado."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    support_document = models.ForeignKey(
        SupportDocument,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="files",
    )
    adjustment_note = models.ForeignKey(
        SupportAdjustmentNote,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="files",
    )
    file_type = models.CharField(max_length=24)  # PDF | XML | ATTACHED_DOC | ZIP
    file_name = models.CharField(max_length=255)
    mime_type = models.CharField(max_length=120, default="application/octet-stream")
    size_bytes = models.PositiveBigIntegerField(default=0)
    sha256_hash = models.CharField(max_length=64, blank=True, default="")
    storage_key = models.CharField(max_length=512)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "support_document_files"
