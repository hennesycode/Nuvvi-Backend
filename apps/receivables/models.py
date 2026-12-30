from __future__ import annotations

import uuid
from decimal import Decimal

from django.conf import settings
from django.db import models


class ReceivableAccount(models.Model):
    """Cuenta por cobrar financiera desacoplada del snapshot fiscal (SalesInvoicePayment)."""

    STATUS_PENDING = "pending"
    STATUS_PARTIAL = "partial"
    STATUS_PAID = "paid"
    STATUS_OVERDUE = "overdue"
    STATUS_CANCELLED = "cancelled"
    STATUS_CHOICES = [
        (STATUS_PENDING, "Pendiente"),
        (STATUS_PARTIAL, "Abonado parcialmente"),
        (STATUS_PAID, "Pagado"),
        (STATUS_OVERDUE, "Vencido"),
        (STATUS_CANCELLED, "Anulado"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey("companies.Company", on_delete=models.PROTECT, related_name="receivable_accounts")
    environment = models.CharField(max_length=20, default="sandbox", db_index=True)
    location = models.ForeignKey(
        "inventory.StorageLocation",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="receivable_accounts",
    )
    customer = models.ForeignKey(
        "contacts.CommercialContact",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="receivable_accounts",
    )
    customer_name = models.CharField(max_length=255)
    customer_dni = models.CharField(max_length=40, blank=True, default="")

    invoice = models.OneToOneField(
        "invoicing.SalesInvoice",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="receivable_account",
    )
    pos_sale = models.OneToOneField(
        "pos.PosSale",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="receivable_account",
    )
    source_number = models.CharField(max_length=60, blank=True, default="", db_index=True)
    currency = models.CharField(max_length=3, default="COP")

    issue_date = models.DateField()
    due_date = models.DateField(db_index=True)

    original_invoice_total = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    initial_cash_paid = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    original_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    debit_adjustments_total = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    credit_adjustments_total = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    paid_total = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    balance_due = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    # Saldo a favor del cliente si notas crédito + abonos superan el valor exigible (nunca oculto).
    credit_balance = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING, db_index=True)
    idempotency_key = models.CharField(max_length=120, unique=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "receivables_account"
        ordering = ["due_date", "-created_at"]
        indexes = [
            models.Index(fields=["company", "environment", "status", "due_date"], name="rcv_acc_comp_env_st_due_idx"),
            models.Index(fields=["company", "environment", "customer"], name="rcv_acc_comp_env_cust_idx"),
            models.Index(fields=["company", "environment", "location"], name="rcv_acc_comp_env_loc_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.source_number or self.id} · {self.customer_name} · {self.balance_due}"


class CustomerPayment(models.Model):
    """Recibo de caja / abono financiero (nunca se elimina; se corrige mediante reverso auditable)."""

    STATUS_ACTIVE = "active"
    STATUS_REVERSED = "reversed"
    STATUS_CHOICES = [
        (STATUS_ACTIVE, "Aplicado"),
        (STATUS_REVERSED, "Reversado"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey("companies.Company", on_delete=models.PROTECT, related_name="customer_payments")
    environment = models.CharField(max_length=20, default="sandbox", db_index=True)
    receipt_number = models.CharField(max_length=40, db_index=True)
    customer = models.ForeignKey(
        "contacts.CommercialContact",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="customer_payments",
    )
    customer_name = models.CharField(max_length=255)
    customer_dni = models.CharField(max_length=40, blank=True, default="")

    payment_date = models.DateField(db_index=True)
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    means_payment_id = models.PositiveIntegerField(default=10)
    means_payment_name = models.CharField(max_length=120, default="Efectivo")
    reference = models.CharField(max_length=120, blank=True, default="")
    notes = models.TextField(blank=True, default="")

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_ACTIVE, db_index=True)
    collection_shift = models.ForeignKey(
        "pos.PosShift", on_delete=models.PROTECT, null=True, blank=True, related_name="receivable_payments"
    )
    cash_movement = models.ForeignKey(
        "pos.PosCashMovement", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    # Hash SHA-256 (64 chars) de empresa+ambiente+clave para evitar colisiones por truncamiento en MySQL 8.4.
    idempotency_key = models.CharField(max_length=64, null=True, blank=True, unique=True)
    # Huella SHA-256 canónica de todos los datos relevantes de la solicitud de pago.
    request_fingerprint = models.CharField(max_length=64, blank=True, default="")

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    reversed_at = models.DateTimeField(null=True, blank=True)
    reversed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    reversal_reason = models.TextField(blank=True, default="")

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "receivables_payment"
        ordering = ["-payment_date", "-created_at"]
        indexes = [
            models.Index(fields=["company", "environment", "status", "payment_date"], name="rcv_pay_comp_env_st_dt_idx"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["company", "environment", "receipt_number"],
                name="rcv_pay_comp_env_receipt_uniq",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.receipt_number} · {self.amount}"


class PaymentApplication(models.Model):
    """Aplicación exacta de un pago a una cuenta por cobrar (trazabilidad financiera)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    account = models.ForeignKey(ReceivableAccount, on_delete=models.PROTECT, related_name="applications")
    payment = models.ForeignKey(CustomerPayment, on_delete=models.PROTECT, related_name="applications")
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    is_reversed = models.BooleanField(default=False, db_index=True)
    reversed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "receivables_payment_application"
        ordering = ["created_at"]
        constraints = [
            models.UniqueConstraint(fields=["account", "payment"], name="rcv_app_acc_pay_uniq"),
        ]


class ReceivableAdjustment(models.Model):
    """Ajuste financiero idempotente sobre cuenta por cobrar por NC, ND o devolución POS."""

    TYPE_CREDIT_NOTE = "credit_note"
    TYPE_DEBIT_NOTE = "debit_note"
    TYPE_POS_RETURN = "pos_return"
    TYPE_CHOICES = [
        (TYPE_CREDIT_NOTE, "Nota crédito"),
        (TYPE_DEBIT_NOTE, "Nota débito"),
        (TYPE_POS_RETURN, "Devolución POS"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    account = models.ForeignKey(ReceivableAccount, on_delete=models.PROTECT, related_name="adjustments")
    adjustment_type = models.CharField(max_length=24, choices=TYPE_CHOICES)
    source_key = models.CharField(max_length=140, unique=True)
    source_number = models.CharField(max_length=60, blank=True, default="")
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    refunded_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    effective_date = models.DateField()
    description = models.CharField(max_length=255, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "receivables_adjustment"
        ordering = ["effective_date", "created_at"]


class ReceivableReversal(models.Model):
    """Registro inmutable de auditoría para cada reverso de pago."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey("companies.Company", on_delete=models.PROTECT, related_name="receivable_reversals")
    environment = models.CharField(max_length=20, default="sandbox")
    payment = models.ForeignKey(CustomerPayment, on_delete=models.PROTECT, related_name="reversals")
    account = models.ForeignKey(ReceivableAccount, on_delete=models.PROTECT, related_name="reversals")
    reversed_amount = models.DecimalField(max_digits=18, decimal_places=2)
    reason = models.TextField()
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "receivables_reversal"
        ordering = ["-created_at"]


class ReceivableSyncIssue(models.Model):
    """Registro auditable de fallos al sincronizar eventos fiscales con cartera (nunca silenciados)."""

    EVENT_INVOICE_CREATED = "invoice_created"
    EVENT_CREDIT_NOTE = "credit_note"
    EVENT_DEBIT_NOTE = "debit_note"
    EVENT_POS_RETURN = "pos_return"
    EVENT_CHOICES = [
        (EVENT_INVOICE_CREATED, "Creación de cuenta desde factura"),
        (EVENT_CREDIT_NOTE, "Aplicación de nota crédito"),
        (EVENT_DEBIT_NOTE, "Aplicación de nota débito"),
        (EVENT_POS_RETURN, "Aplicación de devolución POS"),
    ]

    STATUS_PENDING = "pending"
    STATUS_RESOLVED = "resolved"
    STATUS_CHOICES = [
        (STATUS_PENDING, "Pendiente de conciliación"),
        (STATUS_RESOLVED, "Resuelto"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey("companies.Company", on_delete=models.PROTECT, related_name="receivable_sync_issues")
    environment = models.CharField(max_length=20, default="sandbox", db_index=True)
    event_type = models.CharField(max_length=32, choices=EVENT_CHOICES)
    source_key = models.CharField(max_length=160, unique=True)
    source_id = models.CharField(max_length=80)
    source_number = models.CharField(max_length=60, blank=True, default="")
    error_message = models.TextField(blank=True, default="")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING, db_index=True)
    attempts = models.PositiveIntegerField(default=1)
    resolved_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "receivables_sync_issue"
        ordering = ["-updated_at"]
        indexes = [
            models.Index(fields=["company", "environment", "status"], name="rcv_sync_comp_env_st_idx"),
        ]
