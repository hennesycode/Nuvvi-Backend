from __future__ import annotations

import uuid
from decimal import Decimal

from django.conf import settings
from django.db import models


class RadianCompanyConfig(models.Model):
    """Configuración RADIAN aislada por empresa y ambiente."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey(
        "companies.Company",
        on_delete=models.CASCADE,
        related_name="radian_configs",
    )
    environment = models.CharField(max_length=20, default="sandbox")
    is_enabled = models.BooleanField(default=True)
    # Por seguridad fiscal, NUVVI inicia siempre en modo manual (send_events = False).
    send_events_auto = models.BooleanField(default=False)
    mailbox_address = models.CharField(max_length=255, blank=True, default="")
    mailbox_provisioned = models.BooleanField(default=False)
    default_reception_person_uuid = models.CharField(max_length=64, blank=True, default="")
    active_event_numbering_id = models.PositiveIntegerField(null=True, blank=True)
    active_event_prefix = models.CharField(max_length=20, blank=True, default="EV")
    active_event_resolution_number = models.CharField(max_length=60, blank=True, default="")
    last_plan_status = models.CharField(max_length=40, default="active")
    last_plan_message = models.CharField(max_length=255, blank=True, default="")
    last_mailbox_quota = models.JSONField(default=dict, blank=True)
    last_synced_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "radian_company_configs"
        constraints = [
            models.UniqueConstraint(
                fields=["company", "environment"],
                name="radian_cfg_company_env_uniq",
            ),
        ]

    def __str__(self) -> str:
        return f"RADIAN Config {self.company_id} ({self.environment})"


class RadianReceptionPerson(models.Model):
    """Personas autorizadas para firmar eventos RADIAN de la empresa."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey(
        "companies.Company",
        on_delete=models.CASCADE,
        related_name="radian_people",
    )
    environment = models.CharField(max_length=20, default="sandbox")
    matias_uuid = models.CharField(max_length=64, db_index=True)
    identity_document_id = models.PositiveIntegerField(default=1)
    identity_document_name = models.CharField(max_length=120, blank=True, default="")
    dni = models.CharField(max_length=20)
    dv = models.CharField(max_length=2, blank=True, default="")
    first_name = models.CharField(max_length=60)
    last_name = models.CharField(max_length=60)
    email = models.EmailField(max_length=100, blank=True, default="")
    job_title = models.CharField(max_length=100, blank=True, default="")
    department = models.CharField(max_length=100, blank=True, default="")
    is_default = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "radian_reception_people"
        constraints = [
            models.UniqueConstraint(
                fields=["company", "environment", "matias_uuid"],
                name="radian_person_company_env_uuid_uniq",
            ),
        ]
        indexes = [
            models.Index(fields=["company", "environment", "is_default"], name="radian_person_default_idx"),
        ]

    @property
    def full_name(self) -> str:
        return f"{self.first_name} {self.last_name}".strip()


class RadianDocument(models.Model):
    """Documento electrónico recibido o emitido con trazabilidad RADIAN."""

    DIRECTION_RECEIVED = "received"
    DIRECTION_ISSUED = "issued"
    DIRECTION_CHOICES = [
        (DIRECTION_RECEIVED, "Recibido"),
        (DIRECTION_ISSUED, "Emitido"),
    ]

    ORIGIN_RECEIVED = "RECEIVED"
    ORIGIN_IMPORTED = "IMPORTED"
    ORIGIN_ISSUED = "ISSUED"

    IMPORT_PENDING = "PENDING"
    IMPORT_PROCESSING = "PROCESSING"
    IMPORT_COMPLETED = "COMPLETED"
    IMPORT_SKIPPED = "SKIPPED"
    IMPORT_FAILED = "FAILED"

    PAYMENT_CREDIT = "credit"
    PAYMENT_CASH = "cash"
    PAYMENT_UNKNOWN = "unknown"

    STATE_PENDING_030 = "pending_030"
    STATE_ACKED_030 = "acked_030"
    STATE_RECEIVED_032 = "received_032"
    STATE_ACCEPTED_033 = "accepted_033"
    STATE_TACIT_034 = "tacit_accepted_034"
    STATE_CLAIMED_031 = "claimed_031"
    STATE_NOT_APPLICABLE = "not_applicable"
    STATE_REQUIRES_ATTENTION = "requires_attention"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey(
        "companies.Company",
        on_delete=models.CASCADE,
        related_name="radian_documents",
    )
    environment = models.CharField(max_length=20, default="sandbox")
    direction = models.CharField(max_length=20, choices=DIRECTION_CHOICES, default=DIRECTION_RECEIVED)
    sales_invoice = models.ForeignKey(
        "invoicing.SalesInvoice",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="radian_documents",
    )
    matias_reception_id = models.PositiveIntegerField(null=True, blank=True, db_index=True)
    cufe_cude = models.CharField(max_length=255)
    document_type_code = models.CharField(max_length=10, default="01")
    folio = models.CharField(max_length=60, blank=True, default="")
    issue_date = models.DateField(null=True, blank=True)
    due_date = models.DateField(null=True, blank=True)
    payment_form = models.CharField(max_length=20, default=PAYMENT_CREDIT)
    payment_means_code = models.CharField(max_length=20, blank=True, default="")
    currency = models.CharField(max_length=10, default="COP")
    subtotal_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    tax_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    total_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    issuer_nit = models.CharField(max_length=32, blank=True, default="")
    issuer_name = models.CharField(max_length=255, blank=True, default="")
    issuer_email = models.CharField(max_length=255, blank=True, default="")
    receiver_nit = models.CharField(max_length=32, blank=True, default="")
    receiver_name = models.CharField(max_length=255, blank=True, default="")
    origin = models.CharField(max_length=20, default=ORIGIN_IMPORTED)
    import_status = models.CharField(max_length=20, default=IMPORT_COMPLETED)
    status_reason = models.TextField(blank=True, default="")
    radian_state = models.CharField(max_length=32, default=STATE_PENDING_030)
    is_credit_eligible = models.BooleanField(default=True)
    raw_metadata = models.JSONField(default=dict, blank=True)
    last_synced_at = models.DateTimeField(null=True, blank=True)
    is_deleted = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "radian_documents"
        constraints = [
            models.UniqueConstraint(
                fields=["company", "environment", "direction", "cufe_cude"],
                name="radian_doc_comp_env_dir_cufe_uniq",
            ),
        ]
        indexes = [
            models.Index(fields=["company", "environment", "direction", "radian_state"], name="radian_doc_state_idx"),
            models.Index(fields=["company", "environment", "issue_date"], name="radian_doc_issue_idx"),
            models.Index(fields=["cufe_cude"], name="radian_doc_cufe_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.folio or self.cufe_cude[:12]} ({self.direction})"


class RadianDocumentFile(models.Model):
    """Metadatos de archivos RADIAN almacenados en R2/almacenamiento privado (sin binarios en BD)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    document = models.ForeignKey(RadianDocument, on_delete=models.CASCADE, related_name="files")
    matias_file_id = models.PositiveIntegerField(null=True, blank=True)
    file_type = models.CharField(max_length=32)
    file_name = models.CharField(max_length=255)
    mime_type = models.CharField(max_length=120, default="application/octet-stream")
    size_bytes = models.PositiveBigIntegerField(default=0)
    sha256_hash = models.CharField(max_length=64, blank=True, default="")
    storage_key = models.CharField(max_length=512)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "radian_document_files"
        indexes = [
            models.Index(fields=["document", "file_type"], name="radian_file_doc_type_idx"),
        ]


class RadianEvent(models.Model):
    """Evento RADIAN (030, 031, 032, 033, 034) asociado a un documento."""

    CODE_030 = "030"
    CODE_031 = "031"
    CODE_032 = "032"
    CODE_033 = "033"
    CODE_034 = "034"
    CODE_CHOICES = [
        (CODE_030, "030 · Acuse de recibo"),
        (CODE_031, "031 · Reclamo"),
        (CODE_032, "032 · Recibo del bien/servicio"),
        (CODE_033, "033 · Aceptación expresa"),
        (CODE_034, "034 · Aceptación tácita"),
    ]

    STATUS_PENDING = "PENDING"
    STATUS_PROCESSING = "PROCESSING"
    STATUS_ACCEPTED = "ACCEPTED"
    STATUS_REJECTED = "REJECTED"
    STATUS_CANCELLED = "CANCELLED"
    STATUS_UNKNOWN = "UNKNOWN"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey(
        "companies.Company",
        on_delete=models.CASCADE,
        related_name="radian_events",
    )
    environment = models.CharField(max_length=20, default="sandbox")
    document = models.ForeignKey(RadianDocument, on_delete=models.CASCADE, related_name="events")
    event_code = models.CharField(max_length=8, choices=CODE_CHOICES)
    matias_event_id = models.PositiveIntegerField(null=True, blank=True, db_index=True)
    event_number = models.CharField(max_length=60, blank=True, default="")
    cude = models.CharField(max_length=255, blank=True, default="")
    status = models.CharField(max_length=24, default=STATUS_PENDING)
    claim_code = models.CharField(max_length=10, blank=True, default="")
    notes = models.CharField(max_length=255, blank=True, default="")
    reception_person_uuid = models.CharField(max_length=64, blank=True, default="")
    idempotency_key = models.UUIDField(default=uuid.uuid4)
    dian_status_code = models.CharField(max_length=20, blank=True, default="")
    dian_status_message = models.TextField(blank=True, default="")
    dian_response_payload = models.JSONField(default=dict, blank=True)
    event_at = models.DateTimeField(null=True, blank=True)
    send_mail_count = models.PositiveIntegerField(default=0)
    last_error_code = models.CharField(max_length=64, blank=True, default="")
    last_error_message = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "radian_events"
        constraints = [
            models.UniqueConstraint(
                fields=["document", "event_code"],
                name="radian_event_doc_code_uniq",
            ),
        ]
        indexes = [
            models.Index(fields=["company", "environment", "status"], name="radian_ev_comp_status_idx"),
            models.Index(fields=["event_code", "status"], name="radian_ev_code_status_idx"),
        ]


class RadianEventAttempt(models.Model):
    """Bitácora inmutable de intentos de transmisión/conciliación de eventos RADIAN."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    event = models.ForeignKey(RadianEvent, on_delete=models.CASCADE, related_name="attempts")
    attempt_number = models.PositiveIntegerField(default=1)
    idempotency_key = models.UUIDField(default=uuid.uuid4)
    source = models.CharField(max_length=24, default="manual")
    http_status = models.PositiveIntegerField(null=True, blank=True)
    outcome = models.CharField(max_length=32, default="pending")
    error_code = models.CharField(max_length=64, blank=True, default="")
    error_message = models.TextField(blank=True, default="")
    request_payload = models.JSONField(default=dict, blank=True)
    response_payload = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "radian_event_attempts"
        ordering = ["-created_at"]


class RadianMailboxMessage(models.Model):
    """Correos recibidos en el buzón electrónico de la empresa en MATIAS."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey(
        "companies.Company",
        on_delete=models.CASCADE,
        related_name="radian_mailbox_messages",
    )
    environment = models.CharField(max_length=20, default="sandbox")
    matias_message_id = models.PositiveIntegerField()
    from_email = models.CharField(max_length=255, blank=True, default="")
    to_email = models.CharField(max_length=255, blank=True, default="")
    subject = models.CharField(max_length=500, blank=True, default="")
    status = models.CharField(max_length=24, default="PENDING")
    received_at = models.DateTimeField(null=True, blank=True)
    processed_at = models.DateTimeField(null=True, blank=True)
    has_attachments = models.BooleanField(default=False)
    error_message = models.TextField(blank=True, default="")
    reason_code = models.CharField(max_length=64, blank=True, default="")
    is_held = models.BooleanField(default=False)
    can_retry = models.BooleanField(default=False)
    document = models.ForeignKey(
        RadianDocument,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="mailbox_messages",
    )
    raw_payload = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "radian_mailbox_messages"
        constraints = [
            models.UniqueConstraint(
                fields=["company", "environment", "matias_message_id"],
                name="radian_mbox_comp_env_msg_uniq",
            ),
        ]
        indexes = [
            models.Index(fields=["company", "environment", "status"], name="radian_mbox_status_idx"),
        ]


class RadianImportJob(models.Model):
    """Registro de importación individual (CUFE), Excel DIAN o masiva (keys)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey(
        "companies.Company",
        on_delete=models.CASCADE,
        related_name="radian_import_jobs",
    )
    environment = models.CharField(max_length=20, default="sandbox")
    import_type = models.CharField(max_length=24)  # track_id | excel | bulk_keys
    status = models.CharField(max_length=24, default="pending")
    total_rows = models.PositiveIntegerField(default=0)
    queued_count = models.PositiveIntegerField(default=0)
    skipped_count = models.PositiveIntegerField(default=0)
    cash_count = models.PositiveIntegerField(default=0)
    error_count = models.PositiveIntegerField(default=0)
    summary_payload = models.JSONField(default=dict, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="radian_import_jobs",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "radian_import_jobs"
        ordering = ["-created_at"]


class RadianImportItem(models.Model):
    """Detalle por fila o clave de un trabajo de importación RADIAN."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    job = models.ForeignKey(RadianImportJob, on_delete=models.CASCADE, related_name="items")
    row_number = models.PositiveIntegerField(null=True, blank=True)
    cufe_cude = models.CharField(max_length=255, blank=True, default="")
    status = models.CharField(max_length=24, default="queued")
    reason_code = models.CharField(max_length=64, blank=True, default="")
    message = models.TextField(blank=True, default="")
    document = models.ForeignKey(
        RadianDocument,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="import_items",
    )

    class Meta:
        db_table = "radian_import_items"


class RadianSyncState(models.Model):
    """Estado de sincronización incremental por empresa, ambiente y flujo."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey(
        "companies.Company",
        on_delete=models.CASCADE,
        related_name="radian_sync_states",
    )
    environment = models.CharField(max_length=20, default="sandbox")
    sync_type = models.CharField(max_length=32)  # receptions | mailbox | issued_events
    last_cursor = models.CharField(max_length=120, blank=True, default="")
    last_synced_at = models.DateTimeField(null=True, blank=True)
    last_status = models.CharField(max_length=24, default="idle")
    last_error = models.TextField(blank=True, default="")

    class Meta:
        db_table = "radian_sync_states"
        constraints = [
            models.UniqueConstraint(
                fields=["company", "environment", "sync_type"],
                name="radian_sync_comp_env_type_uniq",
            ),
        ]


class RadianDeadline(models.Model):
    """Plazo legal de 3 días hábiles colombianos desde el evento 032."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey(
        "companies.Company",
        on_delete=models.CASCADE,
        related_name="radian_deadlines",
    )
    environment = models.CharField(max_length=20, default="sandbox")
    document = models.OneToOneField(
        RadianDocument,
        on_delete=models.CASCADE,
        related_name="deadline",
    )
    goods_receipt_at = models.DateTimeField()
    deadline_at = models.DateTimeField()
    status = models.CharField(max_length=32, default="active")
    alert_sent_24h = models.BooleanField(default=False)
    alert_sent_expired = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "radian_deadlines"
        indexes = [
            models.Index(fields=["company", "environment", "status"], name="radian_dl_comp_status_idx"),
            models.Index(fields=["deadline_at"], name="radian_dl_at_idx"),
        ]


class RadianUsageRecord(models.Model):
    """Conteo de consumo RADIAN separado de recepción/buzón y emisión."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey(
        "companies.Company",
        on_delete=models.CASCADE,
        related_name="radian_usage_records",
    )
    environment = models.CharField(max_length=20, default="sandbox")
    usage_type = models.CharField(max_length=32)  # event_030..034 | mailbox_reception
    document = models.ForeignKey(
        RadianDocument,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="usage_records",
    )
    event = models.ForeignKey(
        RadianEvent,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="usage_records",
    )
    quantity = models.PositiveIntegerField(default=1)
    idempotency_key = models.CharField(max_length=120, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "radian_usage_records"
        indexes = [
            models.Index(fields=["company", "environment", "usage_type"], name="radian_usage_comp_type_idx"),
        ]
