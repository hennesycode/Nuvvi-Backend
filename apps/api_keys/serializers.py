import re

from rest_framework import serializers

from .models import ApiKey, WebhookDelivery, WebhookEndpoint
from .webhook_service import ALLOWED_EVENT_CODES, validate_webhook_url

NAME_RE = re.compile(r"^[\w\s\-.áéíóúÁÉÍÓÚñÑ]{3,100}$")


class ApiKeySerializer(serializers.ModelSerializer):
    secret_masked = serializers.CharField(source="masked_secret", read_only=True)
    expires_at = serializers.SerializerMethodField()
    created_by_name = serializers.SerializerMethodField()

    class Meta:
        model = ApiKey
        fields = [
            "id",
            "name",
            "public_key",
            "secret_masked",
            "status",
            "is_active",
            "created_at",
            "regenerated_at",
            "revoked_at",
            "last_used_at",
            "expires_at",
            "created_by_name",
        ]
        read_only_fields = fields

    def get_expires_at(self, obj):
        return None

    def get_created_by_name(self, obj):
        if not obj.created_by:
            return None
        return getattr(obj.created_by, "full_name", None) or obj.created_by.email


class ApiKeyCreateSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=100, trim_whitespace=True)

    def validate_name(self, value: str) -> str:
        cleaned = " ".join((value or "").split())
        if len(cleaned) < 3:
            raise serializers.ValidationError("El nombre debe tener al menos 3 caracteres.")
        if len(cleaned) > 100:
            raise serializers.ValidationError("El nombre no puede superar los 100 caracteres.")
        if not NAME_RE.match(cleaned):
            raise serializers.ValidationError("Usa solo letras, números, espacios, guiones o puntos.")
        return cleaned


class WebhookEndpointSerializer(serializers.ModelSerializer):
    signing_secret_masked = serializers.CharField(source="masked_secret", read_only=True)
    created_by_name = serializers.SerializerMethodField()

    class Meta:
        model = WebhookEndpoint
        fields = [
            "id",
            "name",
            "url",
            "events",
            "signing_secret_masked",
            "status",
            "is_active",
            "created_at",
            "regenerated_at",
            "revoked_at",
            "last_delivered_at",
            "last_status_code",
            "created_by_name",
        ]
        read_only_fields = fields

    def get_created_by_name(self, obj):
        if not obj.created_by:
            return None
        return getattr(obj.created_by, "full_name", None) or obj.created_by.email


class WebhookEndpointCreateSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=100, trim_whitespace=True)
    url = serializers.CharField(max_length=500, trim_whitespace=True)
    events = serializers.ListField(
        child=serializers.CharField(max_length=80),
        min_length=1,
    )

    def validate_name(self, value: str) -> str:
        cleaned = " ".join((value or "").split())
        if len(cleaned) < 3:
            raise serializers.ValidationError("El nombre debe tener al menos 3 caracteres.")
        if not NAME_RE.match(cleaned):
            raise serializers.ValidationError("Usa solo letras, números, espacios, guiones o puntos.")
        return cleaned

    def validate_url(self, value: str) -> str:
        try:
            return validate_webhook_url(value)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc)) from exc

    def validate_events(self, value: list[str]) -> list[str]:
        cleaned = []
        for evt in value:
            code = (evt or "").strip()
            if code not in ALLOWED_EVENT_CODES:
                raise serializers.ValidationError(f"Evento no soportado: {code}")
            if code not in cleaned:
                cleaned.append(code)
        if not cleaned:
            raise serializers.ValidationError("Selecciona al menos un evento.")
        return cleaned


class WebhookDeliverySerializer(serializers.ModelSerializer):
    class Meta:
        model = WebhookDelivery
        fields = [
            "id",
            "event_id",
            "event_type",
            "status",
            "http_status",
            "latency_ms",
            "response_excerpt",
            "created_at",
        ]
        read_only_fields = fields
