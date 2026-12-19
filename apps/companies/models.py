import uuid

from django.conf import settings
from django.db import models


class Company(models.Model):
    LOCAL_DRAFT = "DRAFT"
    LOCAL_ACTIVE = "ACTIVE"
    LOCAL_SUSPENDED = "SUSPENDED"
    LOCAL_ARCHIVED = "ARCHIVED"
    LOCAL_STATUS_CHOICES = [
        (LOCAL_DRAFT, "Borrador"),
        (LOCAL_ACTIVE, "Activa"),
        (LOCAL_SUSPENDED, "Suspendida"),
        (LOCAL_ARCHIVED, "Archivada"),
    ]

    ONBOARDING_COMPANY_REGISTERED = "COMPANY_REGISTERED"
    ONBOARDING_TAX_INFORMATION_PENDING = "TAX_INFORMATION_PENDING"
    ONBOARDING_DIAN_SOFTWARE_PENDING = "DIAN_SOFTWARE_PENDING"
    ONBOARDING_RESOLUTION_PENDING = "RESOLUTION_PENDING"
    ONBOARDING_CERTIFICATE_PENDING = "CERTIFICATE_PENDING"
    ONBOARDING_READY_TO_INVOICE = "READY_TO_INVOICE"
    ONBOARDING_CHOICES = [
        (ONBOARDING_COMPANY_REGISTERED, "Empresa registrada"),
        (ONBOARDING_TAX_INFORMATION_PENDING, "Datos tributarios pendientes"),
        (ONBOARDING_DIAN_SOFTWARE_PENDING, "Software DIAN pendiente"),
        (ONBOARDING_RESOLUTION_PENDING, "Resolución pendiente"),
        (ONBOARDING_CERTIFICATE_PENDING, "Certificado pendiente"),
        (ONBOARDING_READY_TO_INVOICE, "Lista para facturar"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # Commercial account grouping: a Tenant may own/manage multiple NITs.
    # Provider client_uuid remains scoped to a CompanyProviderLink + environment.
    tenant = models.ForeignKey("tenants.Tenant", on_delete=models.PROTECT, null=True, blank=True, related_name="companies")
    environment = models.CharField(max_length=20, default="sandbox")
    legal_name = models.CharField(max_length=255)
    trade_name = models.CharField(max_length=250, blank=True, default="")
    nit = models.CharField(max_length=50, db_index=True)
    email = models.EmailField(db_index=True)
    owner_first_name = models.CharField(max_length=120)
    owner_last_name = models.CharField(max_length=120)
    owner_user = models.ForeignKey("accounts.User", on_delete=models.SET_NULL, related_name="owned_companies", null=True, blank=True)
    identity_document_id = models.CharField(max_length=50, blank=True, default="")
    identity_document_code = models.CharField(max_length=20, blank=True, default="")
    identity_document_name = models.CharField(max_length=120, blank=True, default="")
    verification_digit = models.CharField(max_length=2, blank=True, default="")
    organization_type_id = models.CharField(max_length=50, blank=True, default="")
    organization_type_code = models.CharField(max_length=20, blank=True, default="")
    organization_type_name = models.CharField(max_length=120, blank=True, default="")
    accounting_regime_id = models.CharField(max_length=50, blank=True, default="")
    accounting_regime_code = models.CharField(max_length=20, blank=True, default="")
    accounting_regime_name = models.CharField(max_length=160, blank=True, default="")
    fiscal_regime_id = models.CharField(max_length=50, blank=True, default="")
    fiscal_regime_code = models.CharField(max_length=20, blank=True, default="")
    fiscal_regime_name = models.CharField(max_length=160, blank=True, default="")
    country_id = models.CharField(max_length=50)
    department_id = models.CharField(max_length=50, blank=True, default="")
    city_id = models.CharField(max_length=50)
    address = models.CharField(max_length=255)
    mobile = models.CharField(max_length=50)
    phone = models.CharField(max_length=50, blank=True, default="")
    notes = models.TextField(blank=True, default="")
    assigned_executive = models.CharField(max_length=120, blank=True, default="")
    local_status = models.CharField(max_length=20, choices=LOCAL_STATUS_CHOICES, default=LOCAL_ACTIVE)
    onboarding_status = models.CharField(max_length=40, choices=ONBOARDING_CHOICES, default=ONBOARDING_COMPANY_REGISTERED)
    is_platform_issuer = models.BooleanField(default=False, db_index=True)
    created_by = models.ForeignKey("accounts.User", on_delete=models.SET_NULL, related_name="companies_created", null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    archived_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "companies"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["environment", "nit"], name="companies_env_nit_idx"),
            models.Index(fields=["environment", "email"], name="companies_env_email_idx"),
            models.Index(fields=["nit", "archived_at"], name="companies_nit_archived_idx"),
            models.Index(fields=["email", "archived_at"], name="companies_email_archived_idx"),
        ]
        constraints = [
            models.UniqueConstraint(fields=["environment", "nit"], name="unique_company_nit_per_environment"),
            models.UniqueConstraint(fields=["environment", "email"], name="unique_company_email_per_environment"),
        ]

    def __str__(self):
        return f"{self.legal_name} ({self.nit})"


class CompanyProviderLink(models.Model):
    PROVIDER_MATIAS = "MATIAS"
    ENVIRONMENT_SANDBOX = "sandbox"
    ENVIRONMENT_PRODUCTION = "production"

    STATUS_NOT_REGISTERED = "NOT_REGISTERED"
    STATUS_PENDING_CREATION = "PENDING_CREATION"
    STATUS_REGISTERED = "REGISTERED"
    STATUS_PENDING_UPDATE = "PENDING_UPDATE"
    STATUS_SYNC_ERROR = "SYNC_ERROR"
    STATUS_REMOTE_CREATED_IDENTIFIERS_PENDING = "REMOTE_CREATED_IDENTIFIERS_PENDING"
    STATUS_REMOTE_DISABLED = "REMOTE_DISABLED"
    STATUS_DELETION_PENDING = "DELETION_PENDING"
    STATUS_REMOTE_NOT_FOUND = "REMOTE_NOT_FOUND"
    STATUS_CHOICES = [
        (STATUS_NOT_REGISTERED, "No registrada"),
        (STATUS_PENDING_CREATION, "Creación pendiente"),
        (STATUS_REGISTERED, "Registrada"),
        (STATUS_PENDING_UPDATE, "Actualización pendiente"),
        (STATUS_SYNC_ERROR, "Error de sincronización"),
        (STATUS_REMOTE_CREATED_IDENTIFIERS_PENDING, "Identificadores pendientes del proveedor"),
        (STATUS_REMOTE_DISABLED, "Desactivada en proveedor"),
        (STATUS_DELETION_PENDING, "Desactivación pendiente"),
        (STATUS_REMOTE_NOT_FOUND, "No encontrada en proveedor"),
    ]

    company = models.ForeignKey(Company, on_delete=models.CASCADE, related_name="provider_links")
    provider = models.CharField(max_length=30, default=PROVIDER_MATIAS)
    environment = models.CharField(max_length=20, default=ENVIRONMENT_SANDBOX)
    parent_company_uuid = models.CharField(max_length=120, blank=True, default="")
    matias_company_id = models.CharField(max_length=120, blank=True, default="")
    matias_client_uuid = models.CharField(max_length=120, blank=True, default="")
    remote_name = models.CharField(max_length=255, blank=True, default="")
    remote_nit = models.CharField(max_length=50, blank=True, default="")
    remote_email = models.EmailField(blank=True, default="")
    provider_status = models.CharField(max_length=40, choices=STATUS_CHOICES, default=STATUS_NOT_REGISTERED)
    enabled_in_provider = models.BooleanField(default=False)
    last_sync_at = models.DateTimeField(null=True, blank=True)
    last_success_at = models.DateTimeField(null=True, blank=True)
    last_error_code = models.CharField(max_length=50, blank=True, default="")
    last_error_message = models.TextField(blank=True, default="")
    last_remote_snapshot = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "company_provider_links"
        constraints = [models.UniqueConstraint(fields=["company", "provider", "environment"], name="unique_company_provider_environment")]
        ordering = ["-updated_at"]

    def __str__(self):
        return f"{self.provider} {self.environment} - {self.company_id}"


class CompanySyncAttempt(models.Model):
    company = models.ForeignKey(Company, on_delete=models.CASCADE, related_name="sync_attempts", null=True, blank=True)
    operation = models.CharField(max_length=40)
    request_identifier = models.CharField(max_length=80, unique=True, null=True, blank=True)
    http_method = models.CharField(max_length=10, blank=True, default="")
    endpoint = models.CharField(max_length=255, blank=True, default="")
    http_status = models.PositiveSmallIntegerField(null=True, blank=True)
    successful = models.BooleanField(default=False)
    error_code = models.CharField(max_length=50, blank=True, default="")
    error_message = models.TextField(blank=True, default="")
    response_time_ms = models.PositiveIntegerField(null=True, blank=True)
    created_by = models.ForeignKey("accounts.User", on_delete=models.SET_NULL, related_name="company_sync_attempts", null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "company_sync_attempts"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.operation} {self.http_status or '-'}"


class CompanyDianProfile(models.Model):
    """Estado de incorporación, software DIAN, certificado, habilitación y gate comercial por empresa."""

    STAGE_PENDING_CONFIG = "pending_config"
    STAGE_CONFIGURED = "configured"
    STAGE_READY_FOR_TEST = "ready_for_test"
    STAGE_TESTING = "testing"
    STAGE_REQUIRES_ATTENTION = "requires_attention"
    STAGE_HABILITATED = "habilitated"
    STAGE_FAILED = "failed"
    STAGE_UNCERTAIN = "uncertain"
    STAGE_CHOICES = [
        (STAGE_PENDING_CONFIG, "Pendiente de configuración"),
        (STAGE_CONFIGURED, "Configurado"),
        (STAGE_READY_FOR_TEST, "Listo para iniciar"),
        (STAGE_TESTING, "En proceso"),
        (STAGE_REQUIRES_ATTENTION, "Requiere atención"),
        (STAGE_HABILITATED, "Finalizado correctamente"),
        (STAGE_FAILED, "Fallido"),
        (STAGE_UNCERTAIN, "Estado incierto"),
    ]

    DIAN_ENV_SIMULATED = "simulated"
    DIAN_ENV_SANDBOX = "sandbox"
    DIAN_ENV_HABILITACION = "dian_habilitacion"
    DIAN_ENV_PRODUCCION = "dian_produccion"
    DIAN_ENV_CHOICES = [
        (DIAN_ENV_SIMULATED, "Simulador local"),
        (DIAN_ENV_SANDBOX, "MATIAS Sandbox"),
        (DIAN_ENV_HABILITACION, "MATIAS Producción · DIAN Habilitación"),
        (DIAN_ENV_PRODUCCION, "MATIAS Producción · DIAN Producción"),
    ]

    CERT_MISSING = "missing"
    CERT_ACTIVE = "active"
    CERT_EXPIRING_SOON = "expiring_soon"
    CERT_EXPIRED = "expired"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.OneToOneField(Company, on_delete=models.CASCADE, related_name="dian_profile")
    onboarding_stage = models.CharField(max_length=32, choices=STAGE_CHOICES, default=STAGE_PENDING_CONFIG)
    dian_environment = models.CharField(max_length=32, choices=DIAN_ENV_CHOICES, default=DIAN_ENV_SANDBOX)

    software_id = models.CharField(max_length=64, blank=True, default="")
    software_identification = models.CharField(max_length=120, blank=True, default="")
    software_pin_encrypted = models.TextField(blank=True, default="")
    testset_id = models.CharField(max_length=120, blank=True, default="")
    technical_key = models.CharField(max_length=160, blank=True, default="")
    integration_type = models.CharField(max_length=40, default="software_propio")
    software_type_id = models.PositiveIntegerField(default=1)
    software_environment_id = models.PositiveIntegerField(default=2)

    certificate_id = models.CharField(max_length=64, blank=True, default="")
    certificate_status = models.CharField(max_length=24, default=CERT_MISSING)
    certificate_expires_at = models.DateTimeField(null=True, blank=True)
    certificate_days_remaining = models.IntegerField(null=True, blank=True)
    certificate_is_test = models.BooleanField(default=False)

    active_test_process_id = models.CharField(max_length=120, blank=True, default="")
    last_test_status = models.CharField(max_length=32, blank=True, default="")
    last_test_summary = models.JSONField(default=dict, blank=True)
    habilitated_at = models.DateTimeField(null=True, blank=True)

    commercial_production_authorized = models.BooleanField(default=False)
    commercial_authorized_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    commercial_authorized_at = models.DateTimeField(null=True, blank=True)

    last_synced_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "company_dian_profiles"

    def __str__(self):
        return f"DIAN {self.company.legal_name} ({self.onboarding_stage})"


class DianHabilitationAttempt(models.Model):
    """Historial auditable de procesos de habilitación automática DIAN vía MATIAS."""

    STATUS_INITIATED = "initiated"
    STATUS_RUNNING = "running"
    STATUS_FINISHED = "finished"
    STATUS_FAILED = "failed"
    STATUS_UNCERTAIN = "uncertain"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey(Company, on_delete=models.CASCADE, related_name="dian_habilitation_attempts")
    environment = models.CharField(max_length=20, default="sandbox")
    software_id = models.CharField(max_length=64)
    testset_id = models.CharField(max_length=120, blank=True, default="")
    provider_process_id = models.CharField(max_length=120, blank=True, default="")
    status = models.CharField(max_length=24, default=STATUS_INITIATED)
    resulting_environment_id = models.IntegerField(null=True, blank=True)
    documents_summary = models.JSONField(default=dict, blank=True)
    response_summary = models.JSONField(default=dict, blank=True)
    error_message = models.TextField(blank=True, default="")
    initiated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "company_dian_habilitation_attempts"
        ordering = ["-created_at"]

    def __str__(self):
        return f"Habilitacion {self.company_id} · {self.software_id} · {self.status}"
