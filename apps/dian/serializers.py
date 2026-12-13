import re
from uuid import UUID
from urllib.parse import urlparse

from rest_framework import serializers
from drf_spectacular.utils import extend_schema_field

from .matias_service import get_default_token_endpoint, get_default_url, normalize_base_url
from .models import MatiasConnection, MatiasDocumentOperation


TOKEN_NAME_PATTERN = re.compile(r"^[A-Za-z0-9 ._-]+$")


def validate_matias_token_name(value):
    name = " ".join(str(value or "").strip().split())
    if not name:
        raise serializers.ValidationError("El nombre del token es obligatorio.")
    if not TOKEN_NAME_PATTERN.fullmatch(name):
        raise serializers.ValidationError("El nombre del token solo puede contener letras sin tilde, números, espacios, guiones, guiones bajos y puntos.")
    return name


class MatiasConnectionSerializer(serializers.ModelSerializer):
    token_preview = serializers.SerializerMethodField()
    environment_label = serializers.CharField(source="get_environment_display", read_only=True)
    default_base_url = serializers.SerializerMethodField()

    class Meta:
        model = MatiasConnection
        fields = [
            "id", "name", "environment", "environment_label", "base_url", "default_base_url", "enabled",
            "timeout_seconds", "retry_attempts", "token_generation_endpoint", "auth_method", "token_preview", "token_external_id",
            "token_name", "token_expires_at", "token_created_at", "authenticated_user_id", "authenticated_user_email", "account_email", "parent_company_uuid", "external_company_id",
            "external_company_name", "external_company_nit", "account_main_email", "linked_companies_count",
            "external_company_status", "membership_plan", "membership_status", "membership_expires_at",
            "membership_documents_available", "membership_documents_consumed", "membership_company_limit", "membership_summary",
            "connection_status", "operational_status", "environment_detected", "multicompany_verified",
            "last_test_at", "last_success_at", "last_error_at", "last_error_code", "last_error_message",
            "last_response_time_ms", "last_test_results", "catalogs_status", "catalogs_synced_count",
            "catalogs_total_count", "catalogs_last_attempt_at", "catalogs_last_synced_at", "catalogs_detail", "created_at", "updated_at",
        ]
        read_only_fields = [
            "id", "auth_method", "token_preview", "token_external_id", "token_expires_at", "token_created_at", "authenticated_user_id", "authenticated_user_email", "external_company_id", "external_company_name", "external_company_nit",
            "account_main_email", "linked_companies_count", "external_company_status", "membership_plan", "membership_status", "membership_expires_at", "membership_documents_available", "membership_documents_consumed", "membership_company_limit", "membership_summary", "connection_status", "operational_status",
            "environment_detected", "multicompany_verified", "last_test_at", "last_success_at", "last_error_at",
            "last_error_code", "last_error_message", "last_response_time_ms", "last_test_results", "catalogs_status",
            "catalogs_synced_count", "catalogs_total_count", "catalogs_last_attempt_at", "catalogs_last_synced_at", "catalogs_detail", "created_at", "updated_at",
        ]

    @extend_schema_field(serializers.CharField())
    def get_token_preview(self, obj):
        # Never return PAT material, including a partially masked token.
        return "Configurado" if obj.encrypted_access_token else "Sin configurar"

    @extend_schema_field(serializers.CharField(allow_blank=True))
    def get_default_base_url(self, obj):
        return get_default_url(obj.environment)

    def validate(self, attrs):
        base_url = normalize_base_url(attrs.get("base_url", getattr(self.instance, "base_url", "")))
        environment = attrs.get("environment", getattr(self.instance, "environment", MatiasConnection.ENVIRONMENT_SANDBOX))
        token_generation_endpoint = attrs.get("token_generation_endpoint", getattr(self.instance, "token_generation_endpoint", get_default_token_endpoint(environment)))
        timeout_seconds = attrs.get("timeout_seconds", getattr(self.instance, "timeout_seconds", 20))
        retry_attempts = attrs.get("retry_attempts", getattr(self.instance, "retry_attempts", 2))
        parent_company_uuid = attrs.get("parent_company_uuid", getattr(self.instance, "parent_company_uuid", ""))
        if not str(base_url).startswith("https://"):
            raise serializers.ValidationError({"base_url": "La URL base debe usar HTTPS."})
        parsed_url = urlparse(base_url)
        if parsed_url.username or parsed_url.password or parsed_url.query or parsed_url.fragment:
            raise serializers.ValidationError({"base_url": "La URL base no debe incluir credenciales, parámetros ni fragmentos."})
        if environment == MatiasConnection.ENVIRONMENT_SANDBOX:
            if parsed_url.hostname != "sandbox-api.matias-api.com" or not parsed_url.path.rstrip("/").endswith("/api/ubl2.1"):
                raise serializers.ValidationError({"base_url": "Sandbox debe usar https://sandbox-api.matias-api.com/api/ubl2.1."})
        elif parsed_url.hostname == "sandbox-api.matias-api.com":
            raise serializers.ValidationError({"base_url": "Producción requiere la URL productiva entregada por MATIAS; no uses la URL Sandbox."})
        attrs["base_url"] = base_url
        if environment not in dict(MatiasConnection.ENVIRONMENT_CHOICES):
            raise serializers.ValidationError({"environment": "Ambiente inválido."})
        if not isinstance(attrs.get("enabled", getattr(self.instance, "enabled", False)), bool):
            raise serializers.ValidationError({"enabled": "Integración activa debe ser booleano."})
        if not 5 <= int(timeout_seconds) <= 120:
            raise serializers.ValidationError({"timeout_seconds": "El timeout debe estar entre 5 y 120 segundos."})
        if int(retry_attempts) < 0:
            raise serializers.ValidationError({"retry_attempts": "Los reintentos deben ser un entero no negativo."})
        if not str(token_generation_endpoint).startswith("/"):
            raise serializers.ValidationError({"token_generation_endpoint": "El endpoint de creación PAT debe iniciar con /."})
        if parent_company_uuid:
            try:
                attrs["parent_company_uuid"] = str(UUID(str(parent_company_uuid).strip()))
            except ValueError:
                raise serializers.ValidationError({"parent_company_uuid": "El UUID de la empresa desarrolladora no es válido."})
        return attrs


class MatiasTokenSerializer(serializers.Serializer):
    access_token = serializers.CharField(write_only=True)
    token_name = serializers.CharField(required=False, allow_blank=True, max_length=120)
    account_email = serializers.EmailField(required=False, allow_blank=True)

    def validate_token_name(self, value):
        return validate_matias_token_name(value) if value else value


class MatiasGeneratePatSerializer(serializers.Serializer):
    email = serializers.EmailField()
    password = serializers.CharField(write_only=True)
    token_name = serializers.CharField(max_length=120)
    description = serializers.CharField(required=False, allow_blank=True, max_length=255)
    expires_in_days = serializers.IntegerField(min_value=1, max_value=90, default=90)

    def validate_token_name(self, value):
        return validate_matias_token_name(value)


DOCUMENT_ENDPOINTS = {
    "invoice": "/invoice",
    "credit_note": "/notes/credit",
    "debit_note": "/notes/debit",
    "pos": "/invoice",
    "support_document": "/ds/document",
    "support_adjustment_note": "/ds/adjustment-note",
    "payroll": "/ep/payroll",
    "payroll_replace": "/ep/payroll/replace",
    "payroll_delete": "/ep/payroll/delete",
}


class MatiasDocumentPreparationSerializer(serializers.Serializer):
    company_id = serializers.UUIDField()
    client_uuid = serializers.CharField(max_length=120, trim_whitespace=True)
    idempotency_key = serializers.CharField(max_length=160)
    document_type = serializers.ChoiceField(choices=tuple(DOCUMENT_ENDPOINTS))
    document_number = serializers.CharField(max_length=120, required=False, allow_blank=True)
    document_uuid = serializers.UUIDField(required=False)
    payload = serializers.JSONField()

    def validate_idempotency_key(self, value):
        value = value.strip()
        if not value:
            raise serializers.ValidationError("La clave de idempotencia es obligatoria.")
        return value

    def validate_client_uuid(self, value):
        if not value:
            raise serializers.ValidationError("El client_uuid MATIAS de la empresa es obligatorio.")
        return value

    def validate_payload(self, value):
        if not isinstance(value, dict) or not value:
            raise serializers.ValidationError("El payload debe ser un objeto JSON no vacío.")
        return value


class MatiasDocumentOperationSerializer(serializers.ModelSerializer):
    company_id = serializers.UUIDField(read_only=True)

    class Meta:
        model = MatiasDocumentOperation
        fields = [
            "id", "company_id", "idempotency_key", "document_type", "endpoint",
            "document_number", "document_uuid", "matias_uuid",
            "dian_document_key", "status", "dian_status", "request_payload", "response_payload",
            "last_error_code", "last_error_message", "created_at", "updated_at",
        ]


# These serializers describe the local API envelopes; they are not provider contracts.
class MatiasEnvironmentRequestSerializer(serializers.Serializer):
    environment = serializers.CharField(required=False)


class MatiasTokenRequestSchema(MatiasTokenSerializer):
    environment = serializers.CharField(required=False)


class MatiasGeneratePatRequestSchema(MatiasGeneratePatSerializer):
    environment = serializers.CharField(required=False)


class MatiasPreparationResponseSerializer(serializers.Serializer):
    created = serializers.BooleanField()
    transmitted = serializers.BooleanField()
    operation = MatiasDocumentOperationSerializer()


class MatiasQueryResponseSerializer(serializers.Serializer):
    operation = MatiasDocumentOperationSerializer()
    provider = serializers.JSONField()
