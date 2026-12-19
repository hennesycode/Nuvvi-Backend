from django.contrib.auth import get_user_model
from rest_framework import serializers

from .models import Lead, LeadActivity

User = get_user_model()


class PublicLeadCaptureSerializer(serializers.Serializer):
    session_token = serializers.UUIDField(required=False, allow_null=True)
    source = serializers.CharField(max_length=60, required=False, default="comenzar")
    source_path = serializers.CharField(max_length=255, required=False, allow_blank=True, default="")

    first_name = serializers.CharField(max_length=120, required=False, allow_blank=True)
    last_name = serializers.CharField(max_length=120, required=False, allow_blank=True)
    phone = serializers.CharField(max_length=32, required=False, allow_blank=True)
    email = serializers.EmailField(required=False, allow_blank=True)
    accepted_terms = serializers.BooleanField(required=False)
    accepted_privacy = serializers.BooleanField(required=False)

    person_type = serializers.ChoiceField(
        choices=[("", ""), ("juridica", "Persona jurídica"), ("natural", "Persona natural")],
        required=False,
        allow_blank=True,
    )
    company_name = serializers.CharField(max_length=200, required=False, allow_blank=True)
    document_type = serializers.ChoiceField(
        choices=[("", ""), ("NIT", "NIT"), ("CC", "CC")],
        required=False,
        allow_blank=True,
    )
    document_number = serializers.CharField(max_length=30, required=False, allow_blank=True)
    verification_digit = serializers.CharField(max_length=2, required=False, allow_blank=True)
    modules = serializers.ListField(
        child=serializers.CharField(max_length=80),
        required=False,
        max_length=20,
    )
    doc_volume = serializers.CharField(max_length=32, required=False, allow_blank=True)
    payroll_size = serializers.CharField(max_length=32, required=False, allow_blank=True)

    preferred_plan_id = serializers.CharField(max_length=32, required=False, allow_blank=True)
    billing_cycle = serializers.ChoiceField(
        choices=[("", ""), ("monthly", "Mensual"), ("yearly", "Anual")],
        required=False,
        allow_blank=True,
    )
    recommended_offer = serializers.JSONField(required=False)
    selected_offer = serializers.JSONField(required=False)
    extra_data = serializers.JSONField(required=False)

    funnel_stage = serializers.ChoiceField(
        choices=Lead.FunnelStage.choices,
        required=False,
    )

    def validate_document_number(self, value: str) -> str:
        return "".join(ch for ch in str(value or "") if ch.isdigit())[:15]

    def validate_phone(self, value: str) -> str:
        cleaned = str(value or "").strip()
        if not cleaned:
            return ""
        plus = "+" if cleaned.startswith("+") else ""
        digits = "".join(ch for ch in cleaned if ch.isdigit())
        return f"{plus}{digits}"[:20]

    def validate_email(self, value: str) -> str:
        return str(value or "").strip().lower()

    def validate_recommended_offer(self, value):
        if value is not None and not isinstance(value, dict):
            raise serializers.ValidationError("Debe ser un objeto JSON.")
        return value

    def validate_selected_offer(self, value):
        if value is not None and not isinstance(value, dict):
            raise serializers.ValidationError("Debe ser un objeto JSON.")
        return value

    def validate_extra_data(self, value):
        if value is not None and not isinstance(value, dict):
            raise serializers.ValidationError("Debe ser un objeto JSON.")
        return value

    def validate(self, attrs):
        token = attrs.get("session_token")
        has_contact = any(
            str(attrs.get(field) or "").strip()
            for field in ("first_name", "last_name", "phone", "email", "company_name")
        )
        if not token and not has_contact:
            raise serializers.ValidationError(
                "Debes enviar al menos un dato de contacto o un session_token existente."
            )
        return attrs


class LeadActivitySerializer(serializers.ModelSerializer):
    actor_name = serializers.SerializerMethodField()
    activity_type_label = serializers.CharField(source="get_activity_type_display", read_only=True)

    class Meta:
        model = LeadActivity
        fields = [
            "id",
            "activity_type",
            "activity_type_label",
            "description",
            "metadata",
            "actor",
            "actor_name",
            "created_at",
        ]

    def get_actor_name(self, obj: LeadActivity) -> str:
        if not obj.actor:
            return "Sistema"
        return obj.actor.full_name or obj.actor.email


class LeadAssigneeSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = ["id", "full_name", "email", "admin_role"]


class LeadListSerializer(serializers.ModelSerializer):
    full_name = serializers.CharField(read_only=True)
    document_display = serializers.CharField(read_only=True)
    funnel_stage_label = serializers.CharField(source="get_funnel_stage_display", read_only=True)
    status_label = serializers.CharField(source="get_status_display", read_only=True)
    assigned_to_name = serializers.SerializerMethodField()
    activity_count = serializers.IntegerField(read_only=True, default=0)

    class Meta:
        model = Lead
        fields = [
            "id",
            "source",
            "source_path",
            "first_name",
            "last_name",
            "full_name",
            "phone",
            "email",
            "person_type",
            "company_name",
            "document_type",
            "document_number",
            "verification_digit",
            "document_display",
            "modules",
            "doc_volume",
            "payroll_size",
            "billing_cycle",
            "recommended_offer",
            "selected_offer",
            "funnel_stage",
            "funnel_stage_label",
            "status",
            "status_label",
            "assigned_to",
            "assigned_to_name",
            "next_followup_at",
            "activity_count",
            "last_activity_at",
            "created_at",
            "updated_at",
        ]

    def get_assigned_to_name(self, obj: Lead) -> str:
        if not obj.assigned_to:
            return ""
        return obj.assigned_to.full_name or obj.assigned_to.email


class LeadDetailSerializer(LeadListSerializer):
    activities = LeadActivitySerializer(many=True, read_only=True)

    class Meta(LeadListSerializer.Meta):
        fields = LeadListSerializer.Meta.fields + [
            "accepted_terms",
            "accepted_privacy",
            "consented_at",
            "preferred_plan_id",
            "extra_data",
            "notes",
            "activities",
        ]


class LeadAdminUpdateSerializer(serializers.ModelSerializer):
    class Meta:
        model = Lead
        fields = ["status", "assigned_to", "next_followup_at", "notes"]

    def validate_assigned_to(self, value):
        if value is None:
            return value
        if not (value.is_superuser or value.admin_role in ("superadmin", "finance", "support")):
            raise serializers.ValidationError("Solo puedes asignar prospectos a usuarios internos de Nuvvi.")
        return value


class LeadNoteCreateSerializer(serializers.Serializer):
    activity_type = serializers.ChoiceField(
        choices=[
            (LeadActivity.ActivityType.NOTE_ADDED, "Nota interna"),
            (LeadActivity.ActivityType.CONTACT_ATTEMPT, "Intento de contacto"),
        ],
        default=LeadActivity.ActivityType.NOTE_ADDED,
    )
    description = serializers.CharField(max_length=2000, trim_whitespace=True)
    status = serializers.ChoiceField(choices=Lead.Status.choices, required=False)
    next_followup_at = serializers.DateTimeField(required=False, allow_null=True)
