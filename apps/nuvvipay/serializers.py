from rest_framework import serializers


class NuvviPayConfigUpdateSerializer(serializers.Serializer):
    is_active = serializers.BooleanField(required=False)
    capture_notifications = serializers.BooleanField(required=False)
    capture_sms = serializers.BooleanField(required=False)
    local_alerts_enabled = serializers.BooleanField(required=False)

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
    source = serializers.ChoiceField(choices=("nequi", "daviplata"))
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
