"""Utilidades compartidas para documentar la API con drf-spectacular."""
from drf_spectacular.utils import OpenApiResponse, OpenApiTypes, inline_serializer
from rest_framework import serializers


def media_module_choices():
    from apps.media.models import MediaAsset
    return MediaAsset.Module.choices


def media_visibility_choices():
    from apps.media.models import MediaAsset
    return MediaAsset.Visibility.choices


class ErrorDetailSerializer(serializers.Serializer):
    """Respuesta uniforme de error con un mensaje legible."""

    detail = serializers.CharField()


class FieldErrorSerializer(serializers.Serializer):
    """Errores de validación por campo.

    DRF devuelve ``{"campo": ["mensaje"]}`` o ``{"detail": "mensaje"}`` según el
    origen del error; el esquema documenta ambas formas sin ocultar detalles.
    """

    detail = serializers.CharField(required=False)
    field_errors = serializers.DictField(
        required=False, help_text="Mapa campo → lista de mensajes de validación."
    )


ERROR_400 = OpenApiResponse(
    response=OpenApiTypes.OBJECT,
    description="Errores de validación por campo o detalle del rechazo.",
)
ERROR_401 = OpenApiResponse(response=ErrorDetailSerializer, description="No autenticado.")
ERROR_403 = OpenApiResponse(response=ErrorDetailSerializer, description="Sin autorización.")
ERROR_404 = OpenApiResponse(response=ErrorDetailSerializer, description="Recurso no encontrado.")
ERROR_409 = OpenApiResponse(
    response=OpenApiTypes.OBJECT,
    description="Conflicto de estado o de idempotencia con datos útiles para reintentar.",
)
ERROR_413 = OpenApiResponse(response=ErrorDetailSerializer, description="Carga demasiado grande.")
ERROR_502 = OpenApiResponse(
    response=OpenApiTypes.OBJECT,
    description="El proveedor externo respondió con un error o de forma ambigua.",
)
ERROR_503 = OpenApiResponse(
    response=ErrorDetailSerializer,
    description="Servicio o dependencia no disponible; no se guardaron cambios.",
)


def paginated_response(name: str, item_serializer):
    """Envoltura de paginación DRF (count/next/previous/results)."""
    return inline_serializer(
        name=name,
        fields={
            "count": serializers.IntegerField(),
            "next": serializers.URLField(allow_null=True),
            "previous": serializers.URLField(allow_null=True),
            "results": item_serializer(many=True),
        },
    )
