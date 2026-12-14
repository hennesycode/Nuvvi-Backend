"""Almacenamiento privado de documentos fiscales (R2 o disco local de desarrollo).

Reutiliza el cliente S3/R2 existente del módulo media. No aplica transformaciones
de imagen: PDF, XML y ZIP se guardan byte a byte.
"""
from __future__ import annotations

from pathlib import Path

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

from apps.media.storage import StorageError, backend_name, get_storage

DOCUMENT_PREFIX = "fiscal"


class LocalDocumentStorage:
    """Disco local compartido (bind/volume) para desarrollo; nunca en producción."""

    def __init__(self, root: str):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        clean = str(key).replace("\\", "/").lstrip("/")
        candidate = (self.root / clean).resolve()
        if not str(candidate).startswith(str(self.root.resolve())):
            raise StorageError("Ruta de documento inválida.")
        return candidate

    def put(self, key: str, data: bytes, *, content_type: str = "", cache_control: str = "") -> None:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def get(self, key: str) -> bytes:
        path = self._path(key)
        if not path.exists():
            raise StorageError("El documento no existe en el almacenamiento local.")
        return path.read_bytes()

    def delete(self, key: str) -> None:
        path = self._path(key)
        if path.exists():
            path.unlink()

    def exists(self, key: str) -> bool:
        return self._path(key).exists()

    def signed_url(self, key: str, ttl: int) -> str | None:
        return None


def get_document_storage():
    if backend_name() == "r2":
        storage = get_storage("private")
        if not getattr(settings, "R2_BUCKET", ""):
            raise ImproperlyConfigured("R2_BUCKET no está configurado para documentos fiscales.")
        return storage
    if getattr(settings, "MEDIA_STORAGE_REQUIRED", False):
        raise ImproperlyConfigured("Los documentos fiscales requieren almacenamiento persistente.")
    root = getattr(settings, "DOCUMENTS_LOCAL_ROOT", "")
    if not root:
        raise ImproperlyConfigured("DOCUMENTS_LOCAL_ROOT no está configurado.")
    return LocalDocumentStorage(root)


def build_document_key(*, environment: str, company_id, invoice_id, document_type: str, version: int, extension: str) -> str:
    from django.utils import timezone

    now = timezone.now()
    ext = extension if extension.startswith(".") else f".{extension}"
    env = "production" if environment == "production" else "sandbox"
    return (
        f"{DOCUMENT_PREFIX}/{env}/private/companies/{company_id}/invoices/"
        f"{now.year}/{now.month:02d}/{invoice_id}/{document_type}-v{version}{ext}"
    )
