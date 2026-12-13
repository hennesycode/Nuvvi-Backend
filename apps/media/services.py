"""Servicio central de carga, entrega y ciclo de vida de imágenes."""
from __future__ import annotations

import hmac
import logging
import re
import time
import uuid
from hashlib import sha256
from urllib.parse import quote

from django.conf import settings
from django.db import transaction
from rest_framework.exceptions import APIException, NotFound, ValidationError

from .models import MediaAsset
from .concurrency import processing_slot
from .processors import process_image
from .storage import StorageError, get_storage
from .validators import validate_payload

logger = logging.getLogger("django")

MODULE_PREFIXES = {
    MediaAsset.Module.PRODUCTS: "inventory/products",
    MediaAsset.Module.CATEGORIES: "inventory/categories",
    MediaAsset.Module.BRANDS: "inventory/brands",
    MediaAsset.Module.LOGOS: "branding/logos",
    MediaAsset.Module.CONTACTS: "contacts",
    MediaAsset.Module.AVATARS: "users/avatars",
    MediaAsset.Module.SERVICES: "services",
    MediaAsset.Module.OTHER: "other",
}


class MediaStorageUnavailable(APIException):
    status_code = 503
    default_detail = "El almacenamiento de imágenes no está disponible. Intenta de nuevo más tarde."
    default_code = "media_storage_unavailable"


class MediaFileUnavailable(NotFound):
    default_detail = "La imagen no está disponible."
    default_code = "media_file_unavailable"


def _segment(value, max_length=64) -> str:
    cleaned = re.sub(r"[^0-9A-Za-z_-]", "", str(value or ""))
    return cleaned[:max_length]


def build_prefix(company, module: str, object_id=None, visibility: str = "private") -> str:
    module = module if module in MODULE_PREFIXES else MediaAsset.Module.OTHER
    environment = _segment(getattr(company, "environment", "") or "sandbox", 20) or "sandbox"
    scope = "public" if visibility == "public" else "private"
    parts = [environment, scope, f"companies/{company.pk}", MODULE_PREFIXES[module]]
    if object_id not in (None, ""):
        parts.append(_segment(object_id))
    return "/".join(parts)


def _cache_control(visibility: str) -> str:
    return "private, no-store" if visibility != "public" else "public, max-age=31536000, immutable"


def _remove_keys(storage, keys):
    for key in keys:
        try:
            storage.delete(key)
        except StorageError:
            logger.warning("No se pudo limpiar el objeto de media %s", key)


def store_image_payload(
    *,
    company,
    payload: bytes,
    filename: str = "",
    module: str = MediaAsset.Module.OTHER,
    object_id=None,
    created_by=None,
    visibility: str = MediaAsset.Visibility.PRIVATE,
    profile: str = "product",
) -> MediaAsset:
    """Valida, procesa y guarda las variantes; compensa si el registro falla."""
    visibility = visibility if visibility in dict(MediaAsset.Visibility.choices) else "private"
    with processing_slot():
        validate_payload(payload)
        processed = process_image(payload, profile)
    asset_uuid = uuid.uuid4()
    prefix = f"{build_prefix(company, module, object_id, visibility)}/{asset_uuid.hex}"
    storage = get_storage(visibility)
    written: list[str] = []
    variants: dict[str, dict] = {}
    try:
        for variant in processed.variants:
            key = f"{prefix}/{variant.name}.webp"
            storage.put(
                key,
                variant.data,
                content_type="image/webp",
                cache_control=_cache_control(visibility),
            )
            written.append(key)
            variants[variant.name] = {
                "key": key,
                "width": variant.width,
                "height": variant.height,
                "size": variant.size,
            }
    except StorageError as exc:
        _remove_keys(storage, written)
        raise MediaStorageUnavailable() from exc

    primary = variants.get("full") or variants.get("logo") or variants.get("avatar") or next(iter(variants.values()))
    try:
        with transaction.atomic():
            asset = MediaAsset.objects.create(
                id=asset_uuid,
                company=company,
                module=module if module in dict(MediaAsset.Module.choices) else MediaAsset.Module.OTHER,
                object_key=primary["key"],
                original_filename=(filename or "")[:255],
                content_type="image/webp",
                width=primary["width"],
                height=primary["height"],
                original_size=processed.original_size,
                optimized_size=sum(item["size"] for item in variants.values()),
                checksum=processed.checksum,
                visibility=visibility,
                status=MediaAsset.Status.READY,
                variants=variants,
                created_by=created_by,
            )
    except Exception:
        _remove_keys(storage, written)
        raise
    return asset


def upload_image(
    *,
    company,
    upload,
    module: str,
    object_id=None,
    created_by=None,
    visibility: str = MediaAsset.Visibility.PRIVATE,
    profile: str = "product",
) -> MediaAsset:
    if upload is None:
        raise ValidationError({"image": "Selecciona una imagen."})
    try:
        upload.seek(0)
    except (AttributeError, OSError):
        pass
    payload = upload.read()
    try:
        upload.seek(0)
    except (AttributeError, OSError):
        pass
    return store_image_payload(
        company=company,
        payload=payload,
        filename=getattr(upload, "name", ""),
        module=module,
        object_id=object_id,
        created_by=created_by,
        visibility=visibility,
        profile=profile,
    )


def open_variant(asset: MediaAsset, variant: str = "full") -> tuple[bytes, str]:
    variants = asset.variants or {}
    chosen = variants.get(variant) or variants.get("full") or next(iter(variants.values()), None)
    if not chosen:
        raise MediaFileUnavailable()
    try:
        data = get_storage(asset.visibility).get(chosen["key"])
    except StorageError as exc:
        logger.warning("Imagen %s no disponible en almacenamiento: %s", asset.pk, exc)
        raise MediaFileUnavailable()
    return data, asset.content_type or "image/webp"


def delete_asset(asset: MediaAsset) -> None:
    """Elimina los objetos y el registro; tolera objetos ya ausentes."""
    storage = get_storage(asset.visibility)
    _remove_keys(storage, [item["key"] for item in (asset.variants or {}).values()])
    asset.delete()


def delete_asset_on_commit(asset: MediaAsset) -> None:
    asset_id = asset.pk
    variants = list((asset.variants or {}).values())
    visibility = asset.visibility
    transaction.on_commit(
        lambda: _delete_by_snapshot(asset_id, variants, visibility)
    )


def _delete_by_snapshot(asset_id, variants, visibility):
    storage = get_storage(visibility)
    _remove_keys(storage, [item["key"] for item in variants])
    MediaAsset.objects.filter(pk=asset_id).delete()


def signed_url(asset: MediaAsset, variant: str = "medium", ttl: int | None = None) -> dict | None:
    """URL temporal firmada para el Worker de Cloudflare (no expone el bucket)."""
    base = (
        getattr(settings, "MEDIA_PUBLIC_BASE_URL", "")
        if asset.visibility == MediaAsset.Visibility.PUBLIC
        else getattr(settings, "MEDIA_PRIVATE_BASE_URL", "")
    )
    secret = getattr(settings, "MEDIA_SIGNING_SECRET", "")
    chosen = (asset.variants or {}).get(variant) or (asset.variants or {}).get("full")
    if not base or not secret or not chosen:
        return None
    ttl = int(ttl or getattr(settings, "MEDIA_URL_TTL_SECONDS", 300))
    max_ttl = int(getattr(settings, "MEDIA_URL_MAX_TTL_SECONDS", 300))
    ttl = max(30, min(ttl, max_ttl))
    expires = int(time.time()) + ttl
    message = f"{chosen['key']}\n{expires}\n{asset.visibility}".encode()
    signature = hmac.new(secret.encode(), message, sha256).hexdigest()
    url = f"{base.rstrip('/')}/{quote(chosen['key'])}?exp={expires}&sig={signature}"
    return {"url": url, "expires_at": expires, "variant": variant}


def signed_variant_urls(asset: MediaAsset, variants=None) -> dict:
    """URLs firmadas por variante para consumo directo del navegador."""
    result = {}
    for name, data in (asset.variants or {}).items():
        if variants is not None and name not in variants:
            continue
        signed = signed_url(asset, name)
        if not signed:
            continue
        result[name] = {
            **signed,
            "width": data.get("width"),
            "height": data.get("height"),
            "size": data.get("size"),
        }
    return result


def delete_company_assets(company) -> int:
    """Limpieza administrativa: elimina todos los activos de una empresa."""
    count = 0
    for asset in MediaAsset.objects.filter(company=company).iterator():
        delete_asset(asset)
        count += 1
    return count
