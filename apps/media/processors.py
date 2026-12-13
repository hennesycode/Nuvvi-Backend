"""Procesamiento de imágenes en memoria con Pillow (sin persistencia en disco)."""
from dataclasses import dataclass, field
from hashlib import sha256
from io import BytesIO
import warnings

from django.conf import settings
from PIL import Image, ImageOps
from rest_framework.exceptions import ValidationError

from .validators import validate_payload


@dataclass(frozen=True)
class VariantSpec:
    name: str
    max_side: int
    quality: int
    lossless: bool = False


@dataclass
class ProcessedVariant:
    name: str
    data: bytes
    width: int
    height: int

    @property
    def size(self):
        return len(self.data)


@dataclass
class ProcessedImage:
    variants: list[ProcessedVariant] = field(default_factory=list)
    width: int = 0
    height: int = 0
    checksum: str = ""
    original_size: int = 0
    source_format: str = ""


def _profile(name: str) -> list[VariantSpec]:
    name = (name or "product").lower()
    if name == "logo":
        return [
            VariantSpec(
                "logo",
                int(getattr(settings, "IMAGE_LOGO_SIZE", 1024)),
                100,
                lossless=True,
            )
        ]
    if name == "avatar":
        return [
            VariantSpec(
                "avatar",
                int(getattr(settings, "IMAGE_AVATAR_SIZE", 256)),
                int(getattr(settings, "IMAGE_AVATAR_QUALITY", 85)),
            )
        ]
    return [
        VariantSpec(
            "thumbnail",
            int(getattr(settings, "IMAGE_THUMBNAIL_SIZE", 160)),
            int(getattr(settings, "IMAGE_THUMBNAIL_QUALITY", 80)),
        ),
        VariantSpec(
            "medium",
            int(getattr(settings, "IMAGE_MEDIUM_SIZE", 640)),
            int(getattr(settings, "IMAGE_MEDIUM_QUALITY", 85)),
        ),
        VariantSpec(
            "full",
            int(getattr(settings, "IMAGE_FULL_SIZE", 1600)),
            int(getattr(settings, "IMAGE_FULL_QUALITY", 90)),
        ),
    ]


def _normalized(image: Image.Image) -> Image.Image:
    """Orientación EXIF, modo de color y limpieza de metadatos sensibles."""
    oriented = ImageOps.exif_transpose(image)
    if oriented.mode in ("RGBA", "LA") or (oriented.mode == "P" and "transparency" in oriented.info):
        source = oriented.convert("RGBA")
    else:
        source = oriented.convert("RGB")
    # Copiar solo píxeles descarta EXIF, ICC, texto y chunks auxiliares.
    clean = Image.new(source.mode, source.size)
    clean.putdata(list(source.getdata()))
    return clean


def process_image(payload: bytes, profile: str = "product", *, output_format: str | None = None) -> ProcessedImage:
    info = validate_payload(payload)
    fmt = (output_format or getattr(settings, "IMAGE_OUTPUT_FORMAT", "WEBP")).upper()
    if fmt != "WEBP":
        raise ValidationError({"image": "IMAGE_OUTPUT_FORMAT debe ser WEBP."})
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        image = Image.open(BytesIO(payload))
        image.load()
        try:
            image = _normalized(image)
        except (OSError, ValueError):
            raise ValidationError({"image": "No se pudo procesar la imagen."})
        processed = ProcessedImage(
            width=image.width,
            height=image.height,
            checksum=sha256(payload).hexdigest(),
            original_size=len(payload),
            source_format=info["format"],
        )
        for spec in _profile(profile):
            working = image.copy()
            # thumbnail nunca amplía: las imágenes pequeñas conservan su tamaño.
            working.thumbnail((spec.max_side, spec.max_side), Image.LANCZOS, reducing_gap=3.0)
            buffer = BytesIO()
            options = {
                "format": "WEBP",
                "method": int(getattr(settings, "IMAGE_WEBP_METHOD", 6)),
            }
            if spec.lossless:
                options.update({"lossless": True, "quality": 100})
            else:
                options.update({"quality": spec.quality})
            working.save(buffer, **options)
            processed.variants.append(
                ProcessedVariant(spec.name, buffer.getvalue(), working.width, working.height)
            )
    return processed
