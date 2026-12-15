from __future__ import annotations

import uuid

from django.conf import settings
from django.db import models


class SupplierProfile(models.Model):
    """Perfil de proveedor vinculado al catálogo único de terceros (CommercialContact)."""

    RESIDENCE_RESIDENT = "resident"
    RESIDENCE_NON_RESIDENT = "non_resident"
    RESIDENCE_PENDING = "pending"
    RESIDENCE_CHOICES = [
        (RESIDENCE_RESIDENT, "Residente en Colombia"),
        (RESIDENCE_NON_RESIDENT, "No residente (exterior)"),
        (RESIDENCE_PENDING, "Pendiente de determinar"),
    ]

    OBLIGATION_OBLIGATED = "obligated"
    OBLIGATION_NOT_OBLIGATED = "not_obligated"
    OBLIGATION_PENDING = "pending"
    OBLIGATION_CHOICES = [
        (OBLIGATION_OBLIGATED, "Obligado a facturar"),
        (OBLIGATION_NOT_OBLIGATED, "No obligado a facturar"),
        (OBLIGATION_PENDING, "Pendiente de verificación"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey("companies.Company", on_delete=models.CASCADE, related_name="supplier_profiles")
    environment = models.CharField(max_length=20, default="sandbox")
    contact = models.ForeignKey(
        "contacts.CommercialContact",
        on_delete=models.PROTECT,
        related_name="supplier_profiles",
    )
    internal_code = models.CharField(max_length=60, blank=True, default="")
    tax_residence = models.CharField(max_length=24, choices=RESIDENCE_CHOICES, default=RESIDENCE_PENDING)
    invoicing_obligation = models.CharField(max_length=24, choices=OBLIGATION_CHOICES, default=OBLIGATION_PENDING)
    vat_condition = models.CharField(max_length=40, blank=True, default="no_responsable")
    commercial_name = models.CharField(max_length=255, blank=True, default="")
    phone = models.CharField(max_length=50, blank=True, default="")
    commercial_contact_name = models.CharField(max_length=120, blank=True, default="")
    economic_activity = models.CharField(max_length=120, blank=True, default="")
    verification_date = models.DateTimeField(null=True, blank=True)
    verification_source = models.CharField(max_length=120, blank=True, default="")
    classification_confirmed = models.BooleanField(default=False)
    rut_reference = models.CharField(max_length=255, blank=True, default="")
    notes = models.TextField(blank=True, default="")
    history = models.JSONField(default=list, blank=True)
    is_active = models.BooleanField(default=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "supplier_profiles"
        ordering = ["contact__company_name", "-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["company", "environment", "contact"],
                name="supplier_comp_env_contact_uniq",
            ),
        ]
        indexes = [
            models.Index(fields=["company", "environment", "is_active"], name="sup_comp_env_active_idx"),
            models.Index(fields=["company", "invoicing_obligation"], name="sup_comp_obligation_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.contact.company_name} ({self.invoicing_obligation})"
