import uuid

from django.conf import settings
from django.contrib.auth.hashers import check_password
from django.db import models
from django.utils import timezone


class NuvviPayConfig(models.Model):
    """Configuración de monitoreo NuvviPay por empresa."""

    company = models.OneToOneField(
        "companies.Company",
        on_delete=models.CASCADE,
        related_name="nuvvipay_config",
    )
    is_active = models.BooleanField(default=True)
    capture_notifications = models.BooleanField(default=True)
    capture_sms = models.BooleanField(default=True)
    local_alerts_enabled = models.BooleanField(default=True)
    voice_id = models.CharField(max_length=64, blank=True, default="es-CO-SalomeNeural")
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    # Token de conexión para iPhone por Atajos (se guarda solo el hash).
    shortcut_token_prefix = models.CharField(max_length=32, blank=True, default="", db_index=True)
    shortcut_token_last4 = models.CharField(max_length=8, blank=True, default="")
    shortcut_token_hash = models.CharField(max_length=255, blank=True, default="")
    shortcut_token_created_at = models.DateTimeField(null=True, blank=True)
    shortcut_token_last_used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "nuvvipay_config"
        verbose_name = "Configuración NuvviPay"
        verbose_name_plural = "Configuraciones NuvviPay"

    def __str__(self):
        return f"NuvviPay · {self.company_id}"

    def verify_shortcut_token(self, raw_token: str) -> bool:
        if not raw_token or not self.shortcut_token_hash:
            return False
        return check_password(raw_token, self.shortcut_token_hash)

    @property
    def has_shortcut_token(self) -> bool:
        return bool(self.shortcut_token_hash)

    @property
    def masked_shortcut_token(self) -> str:
        if not self.shortcut_token_hash:
            return ""
        return f"{self.shortcut_token_prefix}{'*' * 12}{self.shortcut_token_last4}"


class NuvviPayDevice(models.Model):
    """Dispositivo móvil vinculado a la empresa para reportar movimientos."""

    class Platform(models.TextChoices):
        ANDROID = "android", "Android"
        IOS = "ios", "iOS"
        UNKNOWN = "unknown", "Desconocido"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        "tenants.Tenant",
        on_delete=models.CASCADE,
        related_name="nuvvipay_devices",
    )
    company = models.ForeignKey(
        "companies.Company",
        on_delete=models.CASCADE,
        related_name="nuvvipay_devices",
    )
    device_uid = models.CharField(max_length=120)
    name = models.CharField(max_length=120, blank=True, default="")
    platform = models.CharField(
        max_length=20,
        choices=Platform.choices,
        default=Platform.ANDROID,
    )
    app_version = models.CharField(max_length=40, blank=True, default="")
    is_active = models.BooleanField(default=True, db_index=True)
    paired_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    last_seen_at = models.DateTimeField(null=True, blank=True)
    last_sync_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "nuvvipay_devices"
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["company", "device_uid"],
                name="unique_nuvvipay_device_per_company",
            ),
        ]
        indexes = [
            models.Index(fields=["company", "is_active"], name="nuvvipay_dev_comp_act_idx"),
        ]

    def __str__(self):
        return f"{self.name or self.device_uid} · {self.company_id}"

    @property
    def platform_label(self):
        return self.get_platform_display()


class NuvviPayPairingCode(models.Model):
    """Código temporal generado desde la web para vincular la app móvil."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        "tenants.Tenant",
        on_delete=models.CASCADE,
        related_name="nuvvipay_pairing_codes",
    )
    company = models.ForeignKey(
        "companies.Company",
        on_delete=models.CASCADE,
        related_name="nuvvipay_pairing_codes",
    )
    code = models.CharField(max_length=12, unique=True, db_index=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)
    used_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "nuvvipay_pairing_codes"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["company", "expires_at"], name="nuvvipay_pair_company_exp_idx"),
        ]

    @property
    def is_valid(self):
        return self.used_at is None and self.expires_at > timezone.now()

    def __str__(self):
        return f"{self.code} · {self.company_id}"


class NuvviPayMovement(models.Model):
    """Movimiento de dinero detectado por la app móvil y recibido en NuvviPay."""

    class Source(models.TextChoices):
        NEQUI = "nequi", "Nequi"
        DAVIPLATA = "daviplata", "Daviplata"
        BANCOLOMBIA = "bancolombia", "Bancolombia"

    class Kind(models.TextChoices):
        NOTIFICATION = "notification", "Notificación"
        SMS = "sms", "SMS"
        MANUAL = "manual", "Manual"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey(
        "tenants.Tenant",
        on_delete=models.CASCADE,
        related_name="nuvvipay_movements",
    )
    company = models.ForeignKey(
        "companies.Company",
        on_delete=models.CASCADE,
        related_name="nuvvipay_movements",
    )
    device = models.ForeignKey(
        NuvviPayDevice,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="movements",
    )
    idempotency_key = models.CharField(max_length=64, unique=True)
    client_event_id = models.CharField(max_length=120)
    source = models.CharField(max_length=20, choices=Source.choices, db_index=True)
    kind = models.CharField(max_length=20, choices=Kind.choices, default=Kind.NOTIFICATION)
    amount_cop = models.BigIntegerField()
    sender_name = models.CharField(max_length=160, blank=True, default="")
    title = models.CharField(max_length=255, blank=True, default="")
    body = models.TextField(blank=True, default="")
    raw_text = models.TextField(blank=True, default="")
    received_at = models.DateTimeField(db_index=True)
    confidence = models.FloatField(default=0)
    rule = models.CharField(max_length=255, blank=True, default="")
    reason = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "nuvvipay_movements"
        ordering = ["-received_at", "-created_at"]
        indexes = [
            models.Index(fields=["company", "received_at"], name="nuvvipay_mov_company_date_idx"),
            models.Index(fields=["company", "source", "received_at"], name="nuvvipay_mov_company_src_idx"),
        ]

    def __str__(self):
        return f"{self.source} {self.amount_cop} · {self.company_id}"
