import secrets

from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.db import models


class ApiKey(models.Model):
    class Status(models.TextChoices):
        ACTIVE = "active", "Activa"
        INACTIVE = "inactive", "Inactiva"
        REVOKED = "revoked", "Revocada"

    tenant = models.ForeignKey("tenants.Tenant", on_delete=models.CASCADE, related_name="api_keys")
    company = models.ForeignKey(
        "companies.Company",
        on_delete=models.CASCADE,
        related_name="api_keys",
        null=True,
        blank=True,
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    name = models.CharField(max_length=120)
    public_key = models.CharField(max_length=80, unique=True, null=True, blank=True)
    key_prefix = models.CharField(max_length=24)
    secret_last4 = models.CharField(max_length=8, default="", blank=True)
    hashed_key = models.CharField(max_length=255)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.ACTIVE)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    regenerated_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    last_used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "api_keys_apikey"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.name} ({self.key_prefix}...)"

    @property
    def masked_secret(self) -> str:
        prefix = self.key_prefix or "nvv_sec_"
        tail = self.secret_last4 or ""
        return f"{prefix}{'•' * 16}{tail}"

    @classmethod
    def generate_public_key(cls) -> str:
        return f"nvv_pub_{secrets.token_urlsafe(18)}"

    @classmethod
    def generate_secret_bundle(cls) -> tuple[str, str, str, str]:
        raw_secret = f"nvv_sec_{secrets.token_urlsafe(32)}"
        prefix = raw_secret[:12]
        last4 = raw_secret[-4:]
        hashed = make_password(raw_secret)
        return raw_secret, prefix, last4, hashed

    def verify_secret(self, raw_secret: str) -> bool:
        if not raw_secret or not self.is_active or self.status != self.Status.ACTIVE:
            return False
        return check_password(raw_secret, self.hashed_key)


class WebhookEndpoint(models.Model):
    class Status(models.TextChoices):
        ACTIVE = "active", "Activo"
        INACTIVE = "inactive", "Inactivo"
        REVOKED = "revoked", "Revocado"

    tenant = models.ForeignKey("tenants.Tenant", on_delete=models.CASCADE, related_name="webhook_endpoints")
    company = models.ForeignKey(
        "companies.Company",
        on_delete=models.CASCADE,
        related_name="webhook_endpoints",
        null=True,
        blank=True,
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    name = models.CharField(max_length=120)
    url = models.URLField(max_length=500)
    events = models.JSONField(default=list)
    secret_prefix = models.CharField(max_length=24, default="whsec_")
    secret_last4 = models.CharField(max_length=8, default="", blank=True)
    encrypted_signing_secret = models.TextField(blank=True, default="")
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.ACTIVE)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    regenerated_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    last_delivered_at = models.DateTimeField(null=True, blank=True)
    last_status_code = models.PositiveSmallIntegerField(null=True, blank=True)

    class Meta:
        db_table = "api_keys_webhook_endpoint"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.name} -> {self.url}"

    @property
    def masked_secret(self) -> str:
        prefix = self.secret_prefix or "whsec_"
        tail = self.secret_last4 or ""
        return f"{prefix}{'•' * 16}{tail}"

    @classmethod
    def generate_signing_secret(cls) -> tuple[str, str, str, str]:
        from apps.dian.matias_service import encrypt_secret

        raw_secret = f"whsec_{secrets.token_urlsafe(32)}"
        prefix = raw_secret[:12]
        last4 = raw_secret[-4:]
        encrypted = encrypt_secret(raw_secret)
        return raw_secret, prefix, last4, encrypted

    def get_signing_secret(self) -> str:
        from apps.dian.matias_service import decrypt_secret

        if not self.encrypted_signing_secret:
            return ""
        return decrypt_secret(self.encrypted_signing_secret)

    def matches_event(self, event_type: str) -> bool:
        patterns = self.events or []
        if not patterns:
            return False
        for pattern in patterns:
            if pattern == "*" or pattern == event_type:
                return True
            if pattern.endswith(".*") and event_type.startswith(pattern[:-1]):
                return True
        return False


class WebhookDelivery(models.Model):
    class DeliveryStatus(models.TextChoices):
        DELIVERED = "delivered", "Entregado"
        FAILED = "failed", "Fallido"

    endpoint = models.ForeignKey(WebhookEndpoint, on_delete=models.CASCADE, related_name="deliveries")
    event_id = models.CharField(max_length=64)
    event_type = models.CharField(max_length=80)
    payload = models.JSONField(default=dict)
    status = models.CharField(max_length=16, choices=DeliveryStatus.choices, default=DeliveryStatus.DELIVERED)
    http_status = models.PositiveSmallIntegerField(null=True, blank=True)
    latency_ms = models.PositiveIntegerField(null=True, blank=True)
    response_excerpt = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "api_keys_webhook_delivery"
        ordering = ["-created_at"]
