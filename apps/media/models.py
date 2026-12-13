import uuid

from django.conf import settings
from django.db import models


class MediaAsset(models.Model):
    """Metadatos de un archivo multimedia; los binarios viven en R2, nunca en MySQL."""

    class Module(models.TextChoices):
        PRODUCTS = "inventory.products", "Productos"
        CATEGORIES = "inventory.categories", "Categorías"
        BRANDS = "inventory.brands", "Marcas"
        LOGOS = "branding.logos", "Logos"
        CONTACTS = "contacts", "Contactos"
        AVATARS = "users.avatars", "Avatares"
        SERVICES = "services", "Servicios"
        OTHER = "other", "Otros"

    class Visibility(models.TextChoices):
        PRIVATE = "private", "Privada"
        PUBLIC = "public", "Pública"

    class Status(models.TextChoices):
        PENDING = "pending", "En proceso"
        READY = "ready", "Lista"
        FAILED = "failed", "Fallida"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey(
        "companies.Company", on_delete=models.CASCADE, related_name="media_assets"
    )
    module = models.CharField(max_length=40, choices=Module.choices, default=Module.OTHER)
    object_key = models.CharField(max_length=512, unique=True)
    original_filename = models.CharField(max_length=255, blank=True, default="")
    content_type = models.CharField(max_length=64, default="image/webp")
    width = models.PositiveIntegerField(default=0)
    height = models.PositiveIntegerField(default=0)
    original_size = models.PositiveBigIntegerField(default=0)
    optimized_size = models.PositiveBigIntegerField(default=0)
    checksum = models.CharField(max_length=64, blank=True, default="", db_index=True)
    visibility = models.CharField(
        max_length=10, choices=Visibility.choices, default=Visibility.PRIVATE
    )
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.READY)
    variants = models.JSONField(default=dict, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="media_assets",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "media_asset"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["company", "module"], name="media_company_module_idx"),
            models.Index(fields=["company", "visibility"], name="media_company_visible_idx"),
        ]

    def __str__(self):
        return f"{self.company_id} · {self.module} · {self.id}"

    @property
    def variant_names(self):
        return list((self.variants or {}).keys())

    def variant(self, name):
        return (self.variants or {}).get(name)
