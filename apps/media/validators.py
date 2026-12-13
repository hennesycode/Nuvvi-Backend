"""Validación real de archivos de imagen (contenido, no extensión)."""
from io import BytesIO
import warnings

from django.conf import settings
from PIL import Image, UnidentifiedImageError
from rest_framework.exceptions import ValidationError

ALLOWED_FORMATS = ("JPEG", "PNG", "WEBP")


def max_upload_bytes():
    return int(getattr(settings, "IMAGE_MAX_UPLOAD_MB", 15)) * 1024 * 1024


def max_pixels():
    return int(getattr(settings, "IMAGE_MAX_PIXELS", 40_000_000))


def validate_payload(payload: bytes) -> dict:
    """Comprueba tamaño, contenido real, formato y resolución antes de procesar."""
    if not payload:
        raise ValidationError({"image": "La imagen está vacía."})
    limit = max_upload_bytes()
    if len(payload) > limit:
        raise ValidationError(
            {"image": f"La imagen supera el máximo de {getattr(settings, 'IMAGE_MAX_UPLOAD_MB', 15)} MB."}
        )
    Image.MAX_IMAGE_PIXELS = max_pixels()
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            probe = Image.open(BytesIO(payload))
            fmt = (probe.format or "").upper()
            width, height = probe.size
            probe.verify()
        image = Image.open(BytesIO(payload))
        image.load()
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise ValidationError({"image": "El archivo no es una imagen JPEG, PNG o WebP válida."})
    if fmt not in ALLOWED_FORMATS:
        raise ValidationError({"image": "Solo se admiten imágenes JPEG, PNG o WebP."})
    if width * height > max_pixels():
        raise ValidationError({"image": "La imagen tiene una resolución demasiado alta."})
    return {"format": fmt, "width": width, "height": height}
