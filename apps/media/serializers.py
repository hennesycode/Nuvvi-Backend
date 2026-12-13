from rest_framework import serializers
from drf_spectacular.utils import OpenApiTypes, extend_schema_field

from .models import MediaAsset


class MediaAssetSerializer(serializers.ModelSerializer):
    """Metadatos públicos del activo; nunca expone credenciales ni claves del bucket."""

    variants = serializers.SerializerMethodField()

    class Meta:
        model = MediaAsset
        fields = [
            "id",
            "module",
            "visibility",
            "content_type",
            "width",
            "height",
            "original_size",
            "optimized_size",
            "checksum",
            "status",
            "variants",
            "created_at",
        ]
        read_only_fields = fields

    @extend_schema_field({
        "type": "object",
        "additionalProperties": {
            "type": "object",
            "properties": {
                "width": {"type": "integer", "nullable": True},
                "height": {"type": "integer", "nullable": True},
                "size": {"type": "integer", "nullable": True},
            },
        },
    })
    def get_variants(self, obj):
        return {
            name: {
                "width": data.get("width"),
                "height": data.get("height"),
                "size": data.get("size"),
            }
            for name, data in (obj.variants or {}).items()
        }


@extend_schema_field(OpenApiTypes.BINARY)
class MediaUploadFileField(serializers.FileField):
    pass


class MediaUploadSchema(serializers.Serializer):
    """Contrato documental; la vista sigue validando la solicitud directamente."""

    image = MediaUploadFileField()
    module = serializers.ChoiceField(choices=MediaAsset.Module.choices, required=False, default="other")
    visibility = serializers.ChoiceField(choices=MediaAsset.Visibility.choices, required=False, default="private")
    object_id = serializers.CharField(required=False, allow_blank=True)
    company_id = serializers.UUIDField(required=False)


class MediaSignedUrlSchema(serializers.Serializer):
    enabled = serializers.BooleanField()
    url = serializers.URLField(required=False)
    expires_at = serializers.IntegerField(required=False, help_text="Timestamp Unix en segundos.")
    variant = serializers.CharField(required=False)
