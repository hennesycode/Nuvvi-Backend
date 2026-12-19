import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone


class Lead(models.Model):
    class FunnelStage(models.TextChoices):
        STEP_1 = "step_1", "Paso 1 · Contacto"
        STEP_2 = "step_2", "Paso 2 · Empresa"
        STEP_3 = "step_3", "Paso 3 · Plan elegido"
        PENDING_PAYMENT = "pending_payment", "Pendiente de pago"
        COMPLETED = "completed", "Pago completado"

    class Status(models.TextChoices):
        TO_CONTACT = "to_contact", "Por contactar"
        NO_RESPONSE = "no_response", "Sin respuesta"
        FOLLOWING_UP = "following_up", "En seguimiento"
        IN_REVIEW = "in_review", "En revisión"
        CONVERTED = "converted", "Convertido"
        CLOSED_LOST = "closed_lost", "No concretado"

    STAGE_ORDER = {
        FunnelStage.STEP_1: 1,
        FunnelStage.STEP_2: 2,
        FunnelStage.STEP_3: 3,
        FunnelStage.PENDING_PAYMENT: 4,
        FunnelStage.COMPLETED: 5,
    }

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    session_token = models.UUIDField(default=uuid.uuid4, unique=True, db_index=True)

    # Origin metadata so any future form on the web feeds this same table.
    source = models.CharField(max_length=60, default="comenzar", db_index=True)
    source_path = models.CharField(max_length=255, blank=True, default="")

    # Step 1: Contact & legal consents
    first_name = models.CharField(max_length=120, blank=True, default="")
    last_name = models.CharField(max_length=120, blank=True, default="")
    phone = models.CharField(max_length=32, blank=True, default="", db_index=True)
    email = models.EmailField(blank=True, default="", db_index=True)
    accepted_terms = models.BooleanField(default=False)
    accepted_privacy = models.BooleanField(default=False)
    consented_at = models.DateTimeField(null=True, blank=True)
    client_ip = models.GenericIPAddressField(null=True, blank=True)

    # Step 2: Company identity & volume
    person_type = models.CharField(max_length=20, blank=True, default="")
    company_name = models.CharField(max_length=200, blank=True, default="")
    document_type = models.CharField(max_length=10, blank=True, default="")
    document_number = models.CharField(max_length=30, blank=True, default="", db_index=True)
    verification_digit = models.CharField(max_length=2, blank=True, default="")
    modules = models.JSONField(default=list, blank=True)
    doc_volume = models.CharField(max_length=32, blank=True, default="")
    payroll_size = models.CharField(max_length=32, blank=True, default="")

    # Step 3: Recommendation & selection
    preferred_plan_id = models.CharField(max_length=32, blank=True, default="")
    billing_cycle = models.CharField(max_length=20, blank=True, default="")
    recommended_offer = models.JSONField(default=dict, blank=True)
    selected_offer = models.JSONField(default=dict, blank=True)

    # Flexible extra fields for future web forms (contact, quote, demos, etc.)
    extra_data = models.JSONField(default=dict, blank=True)

    # Two-axis status
    funnel_stage = models.CharField(
        max_length=30,
        choices=FunnelStage.choices,
        default=FunnelStage.STEP_1,
        db_index=True,
    )
    status = models.CharField(
        max_length=30,
        choices=Status.choices,
        default=Status.TO_CONTACT,
        db_index=True,
    )

    # Customer service management
    assigned_to = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="assigned_leads",
    )
    notes = models.TextField(blank=True, default="")
    next_followup_at = models.DateTimeField(null=True, blank=True)
    last_activity_at = models.DateTimeField(default=timezone.now, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "leads"
        ordering = ["-last_activity_at", "-created_at"]
        indexes = [
            models.Index(fields=["status", "funnel_stage"], name="leads_status_stage_idx"),
            models.Index(fields=["source", "created_at"], name="leads_source_created_idx"),
        ]

    @property
    def full_name(self) -> str:
        return f"{self.first_name} {self.last_name}".strip()

    @property
    def document_display(self) -> str:
        if not self.document_number:
            return ""
        if self.document_type == "NIT" and self.verification_digit:
            return f"NIT {self.document_number}-{self.verification_digit}"
        if self.document_type:
            return f"{self.document_type} {self.document_number}"
        return self.document_number

    def __str__(self) -> str:
        label = self.company_name or self.full_name or self.email or str(self.session_token)
        return f"{label} ({self.get_status_display()})"


class LeadActivity(models.Model):
    class ActivityType(models.TextChoices):
        CAPTURED = "captured", "Lead capturado"
        STAGE_UPDATED = "stage_updated", "Avance en embudo"
        STATUS_CHANGED = "status_changed", "Cambio de estado"
        NOTE_ADDED = "note_added", "Nota interna"
        CONTACT_ATTEMPT = "contact_attempt", "Intento de contacto"
        ASSIGNED = "assigned", "Asignación"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    lead = models.ForeignKey(Lead, on_delete=models.CASCADE, related_name="activities")
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="lead_activities",
    )
    activity_type = models.CharField(max_length=30, choices=ActivityType.choices)
    description = models.TextField()
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "lead_activities"
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.lead_id} · {self.get_activity_type_display()}"
