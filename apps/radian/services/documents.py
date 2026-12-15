from __future__ import annotations

import hashlib
import io
import os
import re
import uuid
import zipfile
from typing import Any

from django.utils import timezone

from apps.companies.models import Company
from apps.invoicing.document_storage import get_document_storage
from apps.radian.models import RadianDocument, RadianDocumentFile

from .matias_client import RadianIntegrationError, call_matias_radian, download_matias_binary

MAX_ZIP_ENTRIES = 50
MAX_ZIP_UNCOMPRESSED_BYTES = 25 * 1024 * 1024  # 25 MB
MAX_DOCUMENT_BYTES = 15 * 1024 * 1024  # 15 MB


def sanitize_filename(name: str, *, fallback: str = "document.xml") -> str:
    base = os.path.basename(str(name or "").replace("\\", "/")).strip()
    clean = re.sub(r"[^A-Za-z0-9._-]", "_", base)
    if not clean or clean in {".", ".."}:
        return fallback
    return clean[:200]


def validate_radian_file_bytes(*, file_type: str, file_name: str, data: bytes) -> None:
    """Valida seguridad de XML y ZIP contra XXE, path traversal y ZIP bombs."""
    if not data:
        raise RadianIntegrationError("El archivo recibido está vacío.", status_code=422)
    if len(data) > MAX_DOCUMENT_BYTES:
        raise RadianIntegrationError("El archivo supera el tamaño máximo permitido.", status_code=422)

    lower_name = file_name.lower()
    if file_type in {"XML", "ATTACHED_DOC", "EVENT_XML"} or lower_name.endswith(".xml"):
        head = data[:4096].decode("utf-8", errors="ignore").upper()
        if "<!DOCTYPE" in head or "<!ENTITY" in head:
            raise RadianIntegrationError(
                "Documento descartado: el XML declara DOCTYPE o entidades no permitidas.",
                status_code=422,
                error_code="UNSAFE_XML_XXE",
            )
    elif file_type in {"ZIP", "EVENT_ZIP"} or lower_name.endswith(".zip"):
        try:
            with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
                infos = zf.infolist()
                if len(infos) > MAX_ZIP_ENTRIES:
                    raise RadianIntegrationError(
                        "El archivo ZIP supera el máximo de entradas permitidas.",
                        status_code=422,
                        error_code="ZIP_TOO_MANY_ENTRIES",
                    )
                total_size = 0
                for info in infos:
                    normalized = info.filename.replace("\\", "/")
                    if normalized.startswith("/") or ".." in normalized.split("/"):
                        raise RadianIntegrationError(
                            "El archivo ZIP contiene rutas inválidas.",
                            status_code=422,
                            error_code="ZIP_PATH_TRAVERSAL",
                        )
                    total_size += int(info.file_size or 0)
                    if total_size > MAX_ZIP_UNCOMPRESSED_BYTES:
                        raise RadianIntegrationError(
                            "El archivo ZIP excede el tamaño descomprimido permitido.",
                            status_code=422,
                            error_code="ZIP_BOMB_DETECTED",
                        )
        except zipfile.BadZipFile as exc:
            raise RadianIntegrationError(
                "El archivo ZIP adjunto está corrupto o no es válido.",
                status_code=422,
                error_code="INVALID_ZIP",
            ) from exc


def build_radian_storage_key(
    *,
    environment: str,
    company_id,
    document_id,
    file_type: str,
    file_name: str,
) -> str:
    now = timezone.now()
    env = "production" if environment == "production" else "sandbox"
    safe_name = sanitize_filename(file_name)
    return (
        f"fiscal/{env}/private/companies/{company_id}/radian/"
        f"{now.year}/{now.month:02d}/{document_id}/{file_type.lower()}-{uuid.uuid4().hex[:10]}-{safe_name}"
    )


def store_radian_document_file(
    *,
    document: RadianDocument,
    file_type: str,
    file_name: str,
    mime_type: str,
    data: bytes,
    matias_file_id: int | None = None,
) -> RadianDocumentFile:
    safe_name = sanitize_filename(file_name)
    validate_radian_file_bytes(file_type=file_type, file_name=safe_name, data=data)
    sha256_hash = hashlib.sha256(data).hexdigest()

    existing = RadianDocumentFile.objects.filter(
        document=document,
        file_type=file_type,
        sha256_hash=sha256_hash,
    ).first()
    if existing:
        return existing

    storage = get_document_storage()
    key = build_radian_storage_key(
        environment=document.environment,
        company_id=document.company_id,
        document_id=document.id,
        file_type=file_type,
        file_name=safe_name,
    )
    storage.put(key, data, content_type=mime_type or "application/octet-stream")
    return RadianDocumentFile.objects.create(
        document=document,
        matias_file_id=matias_file_id,
        file_type=file_type,
        file_name=safe_name,
        mime_type=mime_type or "application/octet-stream",
        size_bytes=len(data),
        sha256_hash=sha256_hash,
        storage_key=key,
    )


def read_radian_file_bytes(radian_file: RadianDocumentFile) -> bytes:
    storage = get_document_storage()
    return storage.get(radian_file.storage_key)


def sync_and_store_reception_files(company: Company, document: RadianDocument) -> list[RadianDocumentFile]:
    """Consulta y descarga los archivos custodiados de una recepción hacia R2 privado."""
    if not document.matias_reception_id:
        return list(document.files.all())

    res = call_matias_radian(
        company,
        f"/events/document-receptions/{document.matias_reception_id}/files",
        method="GET",
    )
    items = ((res.get("data") or {}).get("dataRecords") or {}).get("data") or []
    stored: list[RadianDocumentFile] = []
    for item in items:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        file_id = int(item["id"])
        existing = RadianDocumentFile.objects.filter(document=document, matias_file_id=file_id).first()
        if existing:
            stored.append(existing)
            continue

        file_type = str(item.get("type_document") or "XML")
        file_name = str(item.get("file_name") or f"documento-{file_id}.xml")
        mime_type = str(item.get("mime_type") or "application/octet-stream")
        dl = download_matias_binary(
            company,
            f"/events/document-receptions/{document.matias_reception_id}/files/{file_id}/download",
        )
        saved = store_radian_document_file(
            document=document,
            file_type=file_type,
            file_name=file_name,
            mime_type=mime_type,
            data=dl["bytes"],
            matias_file_id=file_id,
        )
        stored.append(saved)
    return stored
