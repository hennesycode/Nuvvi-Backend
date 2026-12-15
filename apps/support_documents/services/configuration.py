from __future__ import annotations

import json
from typing import Any

from django.utils import timezone

from apps.companies.models import Company, CompanyDianProfile
from apps.dian.matias_service import encrypt_secret
from apps.radian.services.matias_client import RadianIntegrationError, call_matias_radian
from apps.support_documents.models import SupportDocumentConfig

DS_SOFTWARE_TYPE_ID = 3
DS_TYPE_DOCUMENT_ID = 11
NA_TYPE_DOCUMENT_ID = 15


def get_or_create_ds_config(company: Company) -> SupportDocumentConfig:
    env = "production" if company.environment == "production" else "sandbox"
    cfg, _ = SupportDocumentConfig.objects.get_or_create(
        company=company,
        environment=env,
        defaults={"software_type_id": DS_SOFTWARE_TYPE_ID},
    )
    return cfg


def sync_ds_software_and_resolutions(company: Company) -> dict[str, Any]:
    """Sincroniza software (type_id=3) y resoluciones (11=DS, 15=NA) desde MATIAS sin tocar type_id=1."""
    cfg = get_or_create_ds_config(company)

    sw_res = call_matias_radian(company, f"/software?type_id={DS_SOFTWARE_TYPE_ID}", method="GET")
    sw_data = sw_res.get("data") or {}
    sw_rows = (sw_data.get("dataRecords") or {}).get("data") or sw_data.get("data") or []
    ds_softwares = [
        r for r in sw_rows if isinstance(r, dict) and int(r.get("type_id") or DS_SOFTWARE_TYPE_ID) == DS_SOFTWARE_TYPE_ID
    ]
    if ds_softwares:
        sw = ds_softwares[0]
        cfg.software_id = str(sw.get("id") or cfg.software_id)
        cfg.software_identification = str(sw.get("identification") or sw.get("software_id") or cfg.software_identification)
        cfg.testset_id = str(sw.get("test_set_id") or cfg.testset_id)

    res_resp = call_matias_radian(company, "/resolutions?active=1&limit=100", method="GET")
    res_data = res_resp.get("data") or {}
    res_rows = (res_data.get("dataRecords") or {}).get("data") or res_data.get("data") or []
    ds_ranges = [r for r in res_rows if isinstance(r, dict) and int(r.get("type_document_id") or 0) == DS_TYPE_DOCUMENT_ID]
    na_ranges = [r for r in res_rows if isinstance(r, dict) and int(r.get("type_document_id") or 0) == NA_TYPE_DOCUMENT_ID]

    if ds_ranges:
        first_ds = ds_ranges[0]
        cfg.ds_remote_id = int(first_ds["id"]) if first_ds.get("id") else cfg.ds_remote_id
        cfg.ds_resolution_number = str(first_ds.get("resolution_number") or "")
        cfg.ds_prefix = str(first_ds.get("prefix") or "DS")
        cfg.ds_range_from = int(first_ds["range_from"]) if first_ds.get("range_from") else None
        cfg.ds_range_up = int(first_ds["range_up"]) if first_ds.get("range_up") else None
        cfg.ds_active = True

    if na_ranges:
        first_na = na_ranges[0]
        cfg.na_remote_id = int(first_na["id"]) if first_na.get("id") else cfg.na_remote_id
        cfg.na_resolution_number = str(first_na.get("resolution_number") or "")
        cfg.na_prefix = str(first_na.get("prefix") or "NAS")
        cfg.na_active = True

    cfg.last_synced_at = timezone.now()
    cfg.save()
    return {"config": cfg, "ds_ranges": ds_ranges, "na_ranges": na_ranges, "softwares": ds_softwares}


def register_ds_software(company: Company, payload: dict[str, Any]) -> SupportDocumentConfig:
    """Registra o actualiza software DIAN para Documento Soporte (type_id=3)."""
    cfg = get_or_create_ds_config(company)
    records = {
        "type_id": DS_SOFTWARE_TYPE_ID,
        "identification": str(payload.get("software_identification") or "").strip(),
        "pin": str(payload.get("pin") or "").strip(),
        "test_set_id": str(payload.get("testset_id") or "").strip(),
    }
    if not records["identification"]:
        raise RadianIntegrationError("El identificador del software (DIAN) es obligatorio.", status_code=422)

    if cfg.software_id:
        res = call_matias_radian(company, f"/software/{cfg.software_id}", method="PUT", payload={"records": json.dumps(records)})
    else:
        res = call_matias_radian(company, "/software", method="POST", payload={"records": json.dumps(records)})

    data = (res.get("data") or {}).get("dataRecord") or res.get("data") or {}
    cfg.software_id = str(data.get("id") or cfg.software_id)
    cfg.software_identification = records["identification"]
    if records["pin"]:
        cfg.software_pin_encrypted = encrypt_secret(records["pin"])
    cfg.testset_id = records["test_set_id"]
    cfg.onboarding_stage = "configured"
    cfg.save()
    return cfg


def register_ds_numbering(company: Company, payload: dict[str, Any]) -> SupportDocumentConfig:
    """Registra resolución de Documento Soporte (11) o numeración de Notas de Ajuste (15)."""
    cfg = get_or_create_ds_config(company)
    doc_type_id = int(payload.get("type_document_id") or DS_TYPE_DOCUMENT_ID)
    if doc_type_id not in {DS_TYPE_DOCUMENT_ID, NA_TYPE_DOCUMENT_ID}:
        raise RadianIntegrationError("type_document_id debe ser 11 (DS) o 15 (Nota de Ajuste).", status_code=422)

    records = {
        "type_document_id": doc_type_id,
        "resolution_number": str(payload.get("resolution_number") or "0").strip(),
        "prefix": str(payload.get("prefix") or ("DS" if doc_type_id == 11 else "NAS")).strip().upper(),
        "invoice_name": str(
            payload.get("invoice_name")
            or ("DOCUMENTO SOPORTE ELECTRONICO" if doc_type_id == 11 else "NOTA DE AJUSTE DOCUMENTO SOPORTE")
        ),
        "range_from": int(payload.get("range_from") or 1),
        "range_up": int(payload.get("range_up") or 999999),
        "date_from": str(payload.get("date_from") or timezone.localdate().isoformat()),
        "date_up": str(payload.get("date_up") or f"{timezone.localdate().year + 2}-12-31"),
        "initial_number": int(payload.get("initial_number") or 1),
        "active": 1,
    }
    call_matias_radian(company, "/resolutions", method="POST", payload={"records": json.dumps(records)})
    sync_ds_software_and_resolutions(company)
    cfg.refresh_from_db()
    return cfg


def evaluate_ds_readiness(company: Company) -> dict[str, Any]:
    """Evalúa requisitos de habilitación y numeración de Documento Soporte (independiente de FEV)."""
    cfg = get_or_create_ds_config(company)
    dian_profile = CompanyDianProfile.objects.filter(company=company).first()
    cert_ok = bool(dian_profile and dian_profile.certificate_status == CompanyDianProfile.CERT_ACTIVE)

    missing: list[str] = []
    if not cfg.software_id and not cfg.software_identification:
        missing.append("Configura el software DIAN de Documento Soporte (type_id = 3).")
    if not cfg.ds_active or not cfg.ds_resolution_number:
        missing.append("Sincroniza o registra una resolución activa de Documento Soporte (tipo 11).")
    if not cfg.na_active:
        missing.append("Configura numeración interna para Notas de Ajuste (tipo 15).")
    if company.environment == "production" and not cert_ok:
        missing.append("El certificado digital debe estar vigente para emitir en producción.")

    return {
        "software_configured": bool(cfg.software_id or cfg.software_identification),
        "certificate_active": cert_ok,
        "ds_numbering_active": bool(cfg.ds_active and cfg.ds_resolution_number),
        "na_numbering_active": bool(cfg.na_active),
        "ready_for_sandbox": bool(cfg.ds_active or company.environment == "sandbox"),
        "ready_for_production": len(missing) == 0,
        "missing": missing,
    }
