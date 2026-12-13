"""Abstracción de almacenamiento: Cloudflare R2 (S3) y memoria para desarrollo/pruebas."""
from __future__ import annotations

import threading

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured


class StorageError(Exception):
    """El almacenamiento no está disponible o el objeto no existe."""


class MemoryStorage:
    """Almacenamiento efímero para desarrollo y pruebas; nunca se usa en producción."""

    _objects: dict[str, bytes] = {}
    _lock = threading.Lock()

    def __init__(self, visibility: str = "private"):
        self.visibility = visibility

    @classmethod
    def clear(cls):
        with cls._lock:
            cls._objects.clear()

    def _key(self, key: str) -> str:
        return f"{self.visibility}:{key}"

    def put(self, key: str, data: bytes, *, content_type: str, cache_control: str = "") -> None:
        with self._lock:
            self._objects[self._key(key)] = data

    def get(self, key: str) -> bytes:
        with self._lock:
            data = self._objects.get(self._key(key))
        if data is None:
            raise StorageError("El objeto no existe en el almacenamiento.")
        return data

    def delete(self, key: str) -> None:
        with self._lock:
            self._objects.pop(self._key(key), None)

    def exists(self, key: str) -> bool:
        with self._lock:
            return self._key(key) in self._objects

    def signed_url(self, key: str, ttl: int) -> str | None:
        return None


class R2Storage:
    """Cloudflare R2 mediante API compatible con S3 (boto3)."""

    def __init__(self, bucket: str):
        if not bucket:
            raise ImproperlyConfigured("Falta el bucket de Cloudflare R2.")
        self.bucket = bucket
        self._client_instance = None

    def _client(self):
        if self._client_instance is not None:
            return self._client_instance
        try:
            import boto3
            from botocore.config import Config
        except ImportError as exc:  # pragma: no cover - dependencia declarada
            raise ImproperlyConfigured("boto3 no está instalado; requerido para R2.") from exc
        account = getattr(settings, "R2_ACCOUNT_ID", "")
        endpoint = getattr(settings, "R2_ENDPOINT_URL", "") or (
            f"https://{account}.r2.cloudflarestorage.com" if account else ""
        )
        access_key = getattr(settings, "R2_ACCESS_KEY_ID", "")
        secret_key = getattr(settings, "R2_SECRET_ACCESS_KEY", "")
        if not endpoint or not access_key or not secret_key:
            raise ImproperlyConfigured("Cloudflare R2 requiere endpoint y credenciales.")
        self._client_instance = boto3.client(
            "s3",
            endpoint_url=endpoint,
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            region_name=getattr(settings, "R2_REGION", "auto"),
            config=Config(
                signature_version="s3v4",
                s3={"addressing_style": "path"},
                retries={"max_attempts": 3, "mode": "standard"},
            ),
        )
        return self._client_instance

    def _translate(self, exc):
        raise StorageError("No se pudo comunicar con Cloudflare R2.") from exc

    def put(self, key: str, data: bytes, *, content_type: str, cache_control: str = "") -> None:
        try:
            self._client().put_object(
                Bucket=self.bucket,
                Key=key,
                Body=data,
                ContentType=content_type,
                CacheControl=cache_control or "private, no-store",
            )
        except Exception as exc:  # boto3/botocore o red
            self._translate(exc)

    def get(self, key: str) -> bytes:
        try:
            response = self._client().get_object(Bucket=self.bucket, Key=key)
            return response["Body"].read()
        except Exception as exc:
            self._translate(exc)

    def delete(self, key: str) -> None:
        try:
            self._client().delete_object(Bucket=self.bucket, Key=key)
        except Exception as exc:
            self._translate(exc)

    def exists(self, key: str) -> bool:
        try:
            self._client().head_object(Bucket=self.bucket, Key=key)
            return True
        except Exception:
            return False

    def signed_url(self, key: str, ttl: int) -> str | None:
        return None


_STORAGE_CACHE: dict[str, object] = {}


def backend_name() -> str:
    return str(getattr(settings, "MEDIA_STORAGE_BACKEND", "memory")).strip().lower()


def get_storage(visibility: str = "private"):
    """Devuelve el almacenamiento configurado. No existe fallback local silencioso."""
    visibility = "public" if visibility == "public" else "private"
    backend = backend_name()
    # R2 usa una única cubeta; el prefijo del objeto diferencia ambiente/visibilidad.
    cache_key = f"{backend}:{visibility}" if backend == "memory" else f"{backend}:bucket"
    if cache_key in _STORAGE_CACHE:
        return _STORAGE_CACHE[cache_key]
    if backend == "memory":
        if getattr(settings, "MEDIA_STORAGE_REQUIRED", False):
            raise ImproperlyConfigured("El backend en memoria no está permitido en producción.")
        storage = MemoryStorage(visibility)
    elif backend == "r2":
        storage = R2Storage(getattr(settings, "R2_BUCKET", ""))
    else:
        raise ImproperlyConfigured(f"MEDIA_STORAGE_BACKEND desconocido: {backend}")
    _STORAGE_CACHE[cache_key] = storage
    return storage


def reset_storage_cache():
    """Para pruebas y cambios de configuración en caliente."""
    _STORAGE_CACHE.clear()
