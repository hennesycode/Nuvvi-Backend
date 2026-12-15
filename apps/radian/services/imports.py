from __future__ import annotations

import base64
import re
from typing import Any

from django.db import transaction

from apps.companies.models import Company
from apps.radian.models import RadianDocument, RadianImportItem, RadianImportJob

from .configuration import get_or_create_radian_config
from .matias_client import RadianIntegrationError, call_matias_radian

MAX_EXCEL_BYTES = 5 * 1024 * 1024
MAX_BULK_KEYS = 5000


def normalize_nit(value: str) -> str:
    """Normaliza un NIT a solo dígitos sin dígito de verificación tras guion ni ceros iniciales."""
    raw = str(value or "").strip()
    if "-" in raw:
        raw = raw.split("-", 1)[0]
    digits = re.sub(r"\D", "", raw)
    return digits.lstrip("0") or digits


def verify_expected_receiver_nit(company: Company, expected_nit: str) -> str:
    company_nit = normalize_nit(company.nit)
    if not expected_nit:
        return company_nit
    normalized_expected = normalize_nit(expected_nit)
    if company_nit and normalized_expected and company_nit != normalized_expected:
        raise RadianIntegrationError(
            f"El NIT receptor ({expected_nit}) no coincide con la empresa activa ({company.nit}).",
            status_code=422,
            error_code="RECEIVER_NIT_MISMATCH",
        )
    return company_nit


def _attach_person_fields(payload: dict[str, Any], reception_person_uuid: str, reception_person: dict[str, Any] | None) -> None:
    if reception_person and isinstance(reception_person, dict):
        payload["reception_person"] = reception_person
    elif reception_person_uuid:
        payload["reception_person_uuid"] = reception_person_uuid


def import_by_track_id(
    company: Company,
    *,
    user=None,
    track_id: str,
    reception_person_uuid: str = "",
    reception_person: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Importa un documento individual por CUFE/CUDE usando POST /events/import-track-id."""
    clean_key = str(track_id or "").strip().lower()
    if len(clean_key) < 10 or len(clean_key) > 255:
        raise RadianIntegrationError(
            "El CUFE/CUDE debe tener entre 10 y 255 caracteres.",
            status_code=422,
            error_code="INVALID_TRACK_ID",
        )

    config = get_or_create_radian_config(company)
    payload: dict[str, Any] = {"trackId": clean_key}
    _attach_person_fields(payload, reception_person_uuid, reception_person)

    res = call_matias_radian(company, "/events/import-track-id", method="POST", payload=payload)
    data = res.get("data") or {}
    matias_id = int(data["id"]) if data.get("id") else None

    with transaction.atomic():
        doc, _ = RadianDocument.objects.update_or_create(
            company=company,
            environment=config.environment,
            direction=RadianDocument.DIRECTION_RECEIVED,
            cufe_cude=clean_key,
            defaults={
                "matias_reception_id": matias_id,
                "origin": RadianDocument.ORIGIN_IMPORTED,
                "import_status": RadianDocument.IMPORT_PENDING,
                "status_reason": str(data.get("message") or "Documento encolado para procesamiento."),
                "receiver_nit": normalize_nit(company.nit),
                "receiver_name": company.legal_name,
                "is_deleted": False,
            },
        )
        job = RadianImportJob.objects.create(
            company=company,
            environment=config.environment,
            import_type="track_id",
            status="processing",
            total_rows=1,
            queued_count=1,
            summary_payload=data,
            created_by=user,
        )
        RadianImportItem.objects.create(
            job=job,
            row_number=1,
            cufe_cude=clean_key,
            status="queued",
            message=str(data.get("message") or "Encolado"),
            document=doc,
        )

    return {"job": job, "document": doc, "matias_response": data}


def import_by_excel(
    company: Company,
    *,
    user=None,
    file_bytes: bytes,
    expected_receiver_nit: str = "",
    reception_person_uuid: str = "",
    reception_person: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Importa facturas recibidas desde Excel exportado de la DIAN (base64, máx 5 MB)."""
    if not file_bytes:
        raise RadianIntegrationError("El archivo Excel está vacío.", status_code=422)
    if len(file_bytes) > MAX_EXCEL_BYTES:
        raise RadianIntegrationError("El archivo Excel supera el tamaño máximo de 5 MB.", status_code=422)

    receiver_nit = verify_expected_receiver_nit(company, expected_receiver_nit)
    config = get_or_create_radian_config(company)

    payload: dict[str, Any] = {
        "document_base64": base64.b64encode(file_bytes).decode("ascii"),
    }
    if receiver_nit:
        payload["expected_receiver_nit"] = receiver_nit
    _attach_person_fields(payload, reception_person_uuid, reception_person)

    res = call_matias_radian(company, "/events/import-excel", method="POST", payload=payload, timeout=60)
    data = res.get("data") or {}
    return _record_batch_import_job(
        company=company,
        environment=config.environment,
        user=user,
        import_type="excel",
        data=data,
    )


def import_by_bulk_keys(
    company: Company,
    *,
    user=None,
    document_keys: list[str],
    expected_receiver_nit: str = "",
    reception_person_uuid: str = "",
    reception_person: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Importa entre 1 y 5.000 CUFEs/CUDEs mediante POST /events/import-bulk-keys."""
    clean_keys = [str(k).strip().lower() for k in (document_keys or []) if str(k).strip()]
    if not clean_keys:
        raise RadianIntegrationError("Debe indicar al menos un CUFE/CUDE.", status_code=422)
    if len(clean_keys) > MAX_BULK_KEYS:
        raise RadianIntegrationError(f"Máximo {MAX_BULK_KEYS} CUFEs por lote.", status_code=422)

    receiver_nit = verify_expected_receiver_nit(company, expected_receiver_nit)
    config = get_or_create_radian_config(company)

    payload: dict[str, Any] = {"document_keys": clean_keys}
    if receiver_nit:
        payload["expected_receiver_nit"] = receiver_nit
    _attach_person_fields(payload, reception_person_uuid, reception_person)

    res = call_matias_radian(company, "/events/import-bulk-keys", method="POST", payload=payload, timeout=60)
    data = res.get("data") or {}
    return _record_batch_import_job(
        company=company,
        environment=config.environment,
        user=user,
        import_type="bulk_keys",
        data=data,
    )


def _record_batch_import_job(
    *,
    company: Company,
    environment: str,
    user,
    import_type: str,
    data: dict[str, Any],
) -> dict[str, Any]:
    total_rows = int(data.get("total_rows") or data.get("requested") or 0)
    queued_count = int(data.get("queued") or 0)
    skipped_count = int(data.get("skipped") or 0)
    cash_count = int(data.get("cash") or 0)
    errors = data.get("errors") or []
    skipped_details = data.get("skipped_details") or []

    status = "completed"
    if queued_count > 0 and (skipped_count > 0 or errors):
        status = "partial"
    elif queued_count == 0 and (errors or skipped_count > 0) and cash_count == 0:
        status = "failed"

    with transaction.atomic():
        job = RadianImportJob.objects.create(
            company=company,
            environment=environment,
            import_type=import_type,
            status=status,
            total_rows=total_rows,
            queued_count=queued_count,
            skipped_count=skipped_count,
            cash_count=cash_count,
            error_count=len(errors),
            summary_payload=data,
            created_by=user,
        )
        for detail in skipped_details:
            if not isinstance(detail, dict):
                continue
            RadianImportItem.objects.create(
                job=job,
                row_number=detail.get("row"),
                cufe_cude=str(detail.get("cufe") or detail.get("key") or ""),
                status="skipped",
                reason_code=str(detail.get("reason_code") or ""),
                message=str(detail.get("message") or ""),
            )
        for err in errors:
            RadianImportItem.objects.create(
                job=job,
                status="error",
                message=str(err),
            )
    return {"job": job, "matias_response": data}
