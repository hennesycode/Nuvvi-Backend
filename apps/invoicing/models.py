import uuid

from django.db import models


class SalesInvoice(models.Model):
    """Documento local de facturación. En 04.1 solo se expone lectura y resumen."""

    STATUS_DRAFT = "draft"
    STATUS_PREPARED = "prepared"
    STATUS_SENDING = "sending"
    STATUS_PENDING = "pending"
    STATUS_VALIDATED = "validated"
    STATUS_REJECTED = "rejected"
    STATUSES = [
        (STATUS_DRAFT, "Borrador"),
        (STATUS_PREPARED, "Preparada"),
        (STATUS_SENDING, "Enviando"),
        (STATUS_PENDING, "Pendiente DIAN"),
        (STATUS_VALIDATED, "Validada"),
        (STATUS_REJECTED, "Rechazada"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey("companies.Company", on_delete=models.PROTECT, related_name="sales_invoices")
    customer = models.ForeignKey(
        "contacts.CommercialContact", on_delete=models.SET_NULL, null=True, blank=True, related_name="sales_invoices"
    )
    customer_name = models.CharField(max_length=255)
    customer_dni = models.CharField(max_length=30)
    status = models.CharField(max_length=20, choices=STATUSES, default=STATUS_DRAFT)
    prefix = models.CharField(max_length=20, null=True, blank=True)
    number = models.CharField(max_length=40, null=True, blank=True)
    document_uuid = models.UUIDField(null=True, blank=True)
    currency = models.CharField(max_length=3, default="COP")
    total = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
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
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["company", "prefix", "number"], name="invoices_company_number_unique"
            ),
        ]

    def __str__(self):
        return f"{self.prefix or ''}{self.number or 'Borrador'} · {self.customer_name}"

    @property
    def display_number(self):
        if self.prefix or self.number:
            return f"{self.prefix or ''}{self.number or ''}"
        return "Borrador"
