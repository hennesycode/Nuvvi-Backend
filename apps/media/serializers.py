from rest_framework import serializers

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

    def get_variants(self, obj):
        return {
            name: {
                "width": data.get("width"),
                "height": data.get("height"),
                "size": data.get("size"),
            }
            for name, data in (obj.variants or {}).items()
        }
