from rest_framework import serializers

from .voice import VOICE_IDS


class NuvviPayConfigUpdateSerializer(serializers.Serializer):
    is_active = serializers.BooleanField(required=False)
    capture_notifications = serializers.BooleanField(required=False)
    capture_sms = serializers.BooleanField(required=False)
    local_alerts_enabled = serializers.BooleanField(required=False)
    voice_id = serializers.CharField(max_length=64, required=False, allow_blank=False)

    def validate_voice_id(self, value):
        cleaned = (value or "").strip()
        if cleaned not in VOICE_IDS:
            raise serializers.ValidationError("La voz seleccionada no está disponible en el catálogo.")
        return cleaned

    def validate(self, attrs):
        if not attrs:
            raise serializers.ValidationError("Debes enviar al menos un campo de configuración.")
        return attrs


class NuvviPayPairingClaimSerializer(serializers.Serializer):
    code = serializers.CharField(max_length=12)
    device_uid = serializers.CharField(max_length=120)
    name = serializers.CharField(max_length=120, required=False, allow_blank=True)
    platform = serializers.ChoiceField(
        choices=("android", "ios", "unknown"),
        required=False,
        default="android",
    )
    app_version = serializers.CharField(max_length=40, required=False, allow_blank=True, default="")

    def validate_code(self, value):
        cleaned = value.strip().upper()
        if not cleaned:
            raise serializers.ValidationError("Ingresa el código de vinculación.")
        return cleaned


class NuvviPayMovementInputSerializer(serializers.Serializer):
    device_id = serializers.UUIDField(required=False)
    client_event_id = serializers.CharField(max_length=120)
    source = serializers.ChoiceField(choices=("nequi", "daviplata", "bancolombia"))
    kind = serializers.ChoiceField(
        choices=("notification", "sms", "manual"),
        required=False,
        default="notification",
    )
    amount_cop = serializers.IntegerField(min_value=1, max_value=999_999_999_999)
    sender_name = serializers.CharField(max_length=160, required=False, allow_blank=True, default="")
    title = serializers.CharField(max_length=255, required=False, allow_blank=True, default="")
    body = serializers.CharField(max_length=4000, required=False, allow_blank=True, default="")
    raw_text = serializers.CharField(max_length=8000, required=False, allow_blank=True, default="")
    received_at = serializers.DateTimeField(required=False)
    confidence = serializers.FloatField(min_value=0, max_value=1, required=False, default=0)
    rule = serializers.CharField(max_length=255, required=False, allow_blank=True, default="")
    reason = serializers.CharField(max_length=1000, required=False, allow_blank=True, default="")

    def validate_client_event_id(self, value):
        cleaned = value.strip()
        if not cleaned:
            raise serializers.ValidationError("client_event_id no puede estar vacío.")
        return cleaned


class NuvviPayDeviceRegisterSerializer(serializers.Serializer):
    device_uid = serializers.CharField(max_length=120)
    name = serializers.CharField(max_length=120, required=False, allow_blank=True, default="")
    platform = serializers.ChoiceField(
        choices=("android", "ios", "unknown"),
        required=False,
        default="android",
    )
    app_version = serializers.CharField(max_length=40, required=False, allow_blank=True, default="")

    def validate_device_uid(self, value):
        cleaned = value.strip()
        if not cleaned:
            raise serializers.ValidationError("El identificador del dispositivo es requerido.")
        return cleaned


class NuvviPayIngestSerializer(serializers.Serializer):
    """Payload flexible para Atajos iOS, plataformas externas y webhooks."""

    type = serializers.ChoiceField(
        choices=("connection", "notification", "sms", "event"),
        required=False,
        default="notification",
    )
    device_uid = serializers.CharField(max_length=120, required=False, allow_blank=True, default="")
    device_name = serializers.CharField(max_length=120, required=False, allow_blank=True, default="")
    device_platform = serializers.ChoiceField(
        choices=("android", "ios", "unknown"),
        required=False,
        allow_blank=True,
        default="",
    )
    app_version = serializers.CharField(max_length=40, required=False, allow_blank=True, default="")
    client_event_id = serializers.CharField(max_length=120, required=False, allow_blank=True, default="")
    source = serializers.ChoiceField(
        choices=("auto", "nequi", "daviplata", "bancolombia"),
        required=False,
        default="auto",
    )
    kind = serializers.ChoiceField(
        choices=("notification", "sms", "manual"),
        required=False,
        allow_blank=True,
        default="",
    )
    text = serializers.CharField(max_length=8000, required=False, allow_blank=True, default="")
    body = serializers.CharField(max_length=4000, required=False, allow_blank=True, default="")
    title = serializers.CharField(max_length=255, required=False, allow_blank=True, default="")
    sender = serializers.CharField(max_length=160, required=False, allow_blank=True, default="")
    amount_cop = serializers.IntegerField(required=False, min_value=1, max_value=999_999_999_999)
    sender_name = serializers.CharField(max_length=160, required=False, allow_blank=True, default="")
    received_at = serializers.DateTimeField(required=False)
    confidence = serializers.FloatField(min_value=0, max_value=1, required=False)
    rule = serializers.CharField(max_length=255, required=False, allow_blank=True, default="")
    reason = serializers.CharField(max_length=1000, required=False, allow_blank=True, default="")

    def validate(self, attrs):
        event_type = attrs.get("type") or "notification"
        has_text = bool(
            (attrs.get("text") or "").strip()
            or (attrs.get("body") or "").strip()
            or (attrs.get("title") or "").strip()
        )
        has_structured = attrs.get("amount_cop") is not None and (attrs.get("source") or "auto") != "auto"
        if event_type == "connection":
            if not (attrs.get("device_name") or "").strip() and not (attrs.get("device_uid") or "").strip():
                raise serializers.ValidationError("Indica device_name o device_uid para conectar el dispositivo.")
            return attrs
        if not has_text and not has_structured:
            raise serializers.ValidationError(
                'Envía type="connection" y device_name para conectar el dispositivo, '
                "o el texto de la notificación/mensaje (text), o los campos estructurados amount_cop y source."
            )
        return attrs


class NuvviPayLoginSerializer(serializers.Serializer):
    email = serializers.CharField(max_length=255)
    password = serializers.CharField(write_only=True, trim_whitespace=False)
    company_id = serializers.UUIDField(required=False)
    device_uid = serializers.CharField(max_length=120, required=False, allow_blank=True)
    name = serializers.CharField(max_length=120, required=False, allow_blank=True)
    platform = serializers.ChoiceField(
        choices=("android", "ios", "unknown"),
        required=False,
        default="android",
    )
    app_version = serializers.CharField(max_length=40, required=False, allow_blank=True, default="")
