import uuid

from django.db import models


class CommercialContact(models.Model):
    TYPE_CUSTOMER = "customer"
    TYPE_SUPPLIER = "supplier"
    TYPE_BOTH = "both"
    CONTACT_TYPE_CHOICES = [
        (TYPE_CUSTOMER, "Cliente"),
        (TYPE_SUPPLIER, "Proveedor"),
        (TYPE_BOTH, "Cliente y proveedor"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey("tenants.Tenant", on_delete=models.PROTECT, related_name="commercial_contacts")
    contact_type = models.CharField(max_length=20, choices=CONTACT_TYPE_CHOICES, default=TYPE_CUSTOMER)

    # Identificación (MATIAS customer)
    identity_document_id = models.CharField(max_length=50)
    identity_document_code = models.CharField(max_length=20, blank=True, default="")
    identity_document_name = models.CharField(max_length=120, blank=True, default="")
    dni = models.CharField(max_length=30, db_index=True)
    verification_digit = models.CharField(max_length=2, blank=True, default="")
    company_name = models.CharField(max_length=255)
    type_organization_id = models.PositiveSmallIntegerField(default=2)

    # Información de contacto y ubicación
    email = models.EmailField(max_length=255)
    mobile = models.CharField(max_length=50, blank=True, default="")
    country_id = models.CharField(max_length=50, default="45")
    country_name = models.CharField(max_length=120, blank=True, default="")
    department_id = models.CharField(max_length=50, blank=True, default="")
    department_name = models.CharField(max_length=120, blank=True, default="")
    city_id = models.CharField(max_length=50, blank=True, default="")
    city_name = models.CharField(max_length=120, blank=True, default="")
    address = models.CharField(max_length=255, blank=True, default="")
    postal_code = models.CharField(max_length=20, blank=True, default="000000")

    # Información tributaria
    tax_regime_id = models.CharField(max_length=50, default="2")
    tax_regime_name = models.CharField(max_length=160, blank=True, default="")
    tax_level_id = models.CharField(max_length=50, default="5")
    tax_level_name = models.CharField(max_length=160, blank=True, default="")
    merchant_registration = models.CharField(max_length=80, blank=True, default="")

    is_active = models.BooleanField(default=True)
    created_by = models.ForeignKey("accounts.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="commercial_contacts_created")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "commercial_contacts"
        ordering = ["company_name", "-created_at"]
        indexes = [
            models.Index(fields=["tenant", "is_active"], name="contacts_tenant_active_idx"),
            models.Index(fields=["tenant", "dni"], name="contacts_tenant_dni_idx"),
        ]
        constraints = [
            models.UniqueConstraint(fields=["tenant", "dni"], name="unique_commercial_contact_dni_per_tenant"),
        ]

    def __str__(self):
        return f"{self.company_name} ({self.dni})"

    def to_matias_customer_payload(self):
        """Return MATIAS UBL 2.1 `customer` object ready for invoice/document emission."""
        payload = {
            "identity_document_id": str(self.identity_document_id),
            "dni": str(self.dni),
            "company_name": self.company_name,
            "type_organization_id": int(self.type_organization_id),
            "tax_regime_id": int(self.tax_regime_id) if str(self.tax_regime_id).isdigit() else 2,
            "tax_level_id": str(self.tax_level_id or "5"),
            "email": self.email,
            "mobile": self.mobile,
            "country_id": str(self.country_id or "45"),
            "city_id": str(self.city_id or ""),
            "address": self.address,
            "postal_code": self.postal_code or "000000",
        }
        if self.merchant_registration:
            payload["merchant_registration"] = self.merchant_registration
        return payload
