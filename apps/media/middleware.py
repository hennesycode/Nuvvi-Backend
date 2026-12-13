"""Guardas tempranas para uploads de media: tamaño antes de parsear/crear temporales."""
import re

from django.http import JsonResponse

from .validators import max_upload_bytes

_UPLOAD_PATH = re.compile(
    r"^/api/(?:media/images|inventory/products/\d+/images|inventory/products/\d+/images/\d+/replace)/?$"
)


class MediaUploadLimitMiddleware:
    """Rechaza por Content-Length antes de que Django lea el multipart.

    Evita que un archivo que excede el límite llegue al manejador temporal de
    Django. Para cuerpos sin Content-Length (chunked), el límite del proxy y la
    validación de la vista siguen aplicando.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.method in ("POST", "PUT", "PATCH") and _UPLOAD_PATH.match(request.path):
            raw_length = request.META.get("CONTENT_LENGTH")
            try:
                length = int(raw_length)
            except (TypeError, ValueError):
                length = 0
            # Margen para las cabeceras multipart.
            limit = max_upload_bytes() + 1024 * 1024
            if length > limit:
                return JsonResponse(
                    {
                        "detail": (
                            "La imagen supera el máximo permitido de "
                            f"{max_upload_bytes() // (1024 * 1024)} MB."
                        )
                    },
                    status=413,
                )
        return self.get_response(request)
