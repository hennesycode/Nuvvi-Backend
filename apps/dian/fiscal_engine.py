"""Motor centralizado de clasificación, desempaquetado y conciliación de respuestas MATIAS API UBL 2.1."""
from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlencode

from .matias_service import matias_request


def extract_matias_shipping_record(raw_data: Any) -> dict[str, Any]:
    """Desempaqueta respuestas directas de emisión o de consulta (`dataRecord` / `shipping_history`)."""
    data = raw_data if isinstance(raw_data, dict) else {}
    record = data.get("dataRecord") if isinstance(data.get("dataRecord"), dict) else None
    shipping = None
    if record and isinstance(record.get("shipping_history"), dict):
        shipping = record["shipping_history"]
    elif isinstance(data.get("shipping_history"), dict):
        shipping = data["shipping_history"]

    # Fuente primaria para estado fiscal y UUIDs según el endpoint usado.
    primary = shipping or record or data
    nested_data = data.get("data") if isinstance(data.get("data"), dict) else {}

    fiscal = None
    for candidate in (primary, record, data, nested_data):
        if isinstance(candidate, dict) and isinstance(candidate.get("response"), dict):
            fiscal = candidate["response"]
            break

    warnings_raw = primary.get("warnings") or data.get("warnings") or []
    warning_codes = [
        str(w.get("code"))
        for w in warnings_raw
        if isinstance(w, dict) and w.get("code")
    ]

    shipping_history_uuid = str(
        (shipping or {}).get("uuid")
        or data.get("uuid")
        or (record or {}).get("shipping_history_uuid")
        or ""
    )
    document_uuid = str(
        (record or {}).get("uuid")
        or (shipping or {}).get("document_uuid")
        or data.get("document_uuid")
        or ""
    )
    cufe = str(
        primary.get("XmlDocumentKey")
        or data.get("XmlDocumentKey")
        or (record or {}).get("cufe")
        or (fiscal or {}).get("XmlDocumentKey")
        or ""
    )
    zip_key = str(
        primary.get("ZipKey")
        or data.get("ZipKey")
        or (record or {}).get("zip_key")
        or ""
    )

    fiscal_number = ""
    for container in (primary, record, data, nested_data):
        if not isinstance(container, dict):
            continue
        for key in ("fiscal_number", "document_number", "number"):
            val = container.get(key)
            if val:
                pref = str(container.get("prefix") or "")
                sval = str(val)
                fiscal_number = sval if (not pref or sval.startswith(pref)) else f"{pref}{sval}"
                break
        if fiscal_number:
            break
    if not fiscal_number and fiscal:
        msg = str(fiscal.get("StatusMessage") or "")
        match = re.search(r"\b([A-Z]{2,6}\d{1,12}|\d{1,20})\b", msg.replace(",", " "))
        if match:
            fiscal_number = match.group(1)

    return {
        "raw": data,
        "record": record,
        "shipping": shipping,
        "primary": primary,
        "fiscal": fiscal,
        "shipping_history_uuid": shipping_history_uuid,
        "document_uuid": document_uuid,
        "cufe": cufe,
        "zip_key": zip_key,
        "fiscal_number": fiscal_number,
        "warning_codes": warning_codes,
    }


def classify_matias_response(response: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
    """Matriz determinística de clasificación MATIAS -> (classification, code, extracted)."""
    extracted = extract_matias_shipping_record(response.get("data"))
    data = extracted["raw"]
    fiscal = extracted["fiscal"]
    warnings = set(extracted["warning_codes"])
    status = int(response.get("status_code") or 0)
    code = str(
        data.get("error_code")
        or data.get("code")
        or (fiscal or {}).get("StatusCode")
        or ""
    )

    if response.get("error_type") == "TIMEOUT" or status in (0, 409, 500, 502, 503, 504):
        return "uncertain", code or ("TIMEOUT" if response.get("error_type") == "TIMEOUT" else f"HTTP_{status}"), extracted

    if "ALREADY_AUTHORIZED_OTHER_CONTENT" in warnings:
        return "rejected", "ALREADY_AUTHORIZED_OTHER_CONTENT", extracted

    if "ALREADY_AUTHORIZED_RECOVERED" in warnings and (extracted["cufe"] or (fiscal and fiscal.get("IsValid") == "true")):
        return "accepted", "ALREADY_AUTHORIZED_RECOVERED", extracted

    if status == 422:
        return "rejected", code or "VALIDATION_ERROR", extracted

    if status in (400, 404):
        return "uncertain", code or "UUID_ALREADY_USED", extracted

    if extracted["zip_key"] and not fiscal:
        return "zip_pending", "ZIP_KEY_PENDING", extracted

    if fiscal and str(fiscal.get("IsValid")).lower() == "true" and str(fiscal.get("StatusCode")) == "00":
        return "accepted", code or "00", extracted

    if fiscal and str(fiscal.get("StatusCode")) == "98":
        return "uncertain", "98", extracted

    if fiscal and str(fiscal.get("IsValid")).lower() == "false":
        return "rejected", code or "DIAN_REJECTED", extracted

    if not response.get("ok"):
        return "uncertain", code or "PROVIDER_ERROR", extracted

    return "uncertain", code or "UNCONFIRMED", extracted


def extract_matias_error_message(
    extracted: dict[str, Any] | None,
    *,
    response: dict[str, Any] | None = None,
    default: str = "Documento rechazado por el proveedor fiscal / DIAN.",
) -> str:
    """Extrae las reglas reales de rechazo (ErrorMessage.string / errors / StatusMessage) sin perder códigos DIAN."""
    ext = extracted if isinstance(extracted, dict) else {}
    data = ext.get("raw") if isinstance(ext.get("raw"), dict) else {}
    fiscal = ext.get("fiscal") if isinstance(ext.get("fiscal"), dict) else {}
    resp = response if isinstance(response, dict) else {}

    parts: list[str] = []

    def _add(val: Any) -> None:
        if val is None:
            return
        if isinstance(val, (list, tuple)):
            for item in val:
                _add(item)
            return
        if isinstance(val, dict):
            for v in val.values():
                _add(v)
            return
        txt = str(val).strip()
        if txt and txt not in parts:
            parts.append(txt)

    err_obj = fiscal.get("ErrorMessage")
    if isinstance(err_obj, dict) and err_obj.get("string"):
        _add(err_obj.get("string"))
    elif err_obj:
        _add(err_obj)

    if data.get("errors"):
        _add(data.get("errors"))

    if not parts:
        _add(fiscal.get("StatusMessage"))
    if not parts:
        _add(data.get("message"))
    if not parts:
        _add(resp.get("error"))

    return "; ".join(parts) if parts else default


def query_matias_status(
    connection,
    *,
    token: str,
    client_uuid: str = "",
    lookup_uuid: str = "",
    track_id: str = "",
    zip_key: str = "",
    timeout: int = 20,
) -> dict[str, Any]:
    """Consulta el estado real en MATIAS usando ZipKey, trackId o UUID (GET /documents/{uuid})."""
    query = f"?{urlencode({'client_uuid': client_uuid})}" if client_uuid else ""
    if zip_key:
        res = matias_request(connection, f"/status/zip/{zip_key}{query}", method="POST", token=token, timeout=timeout)
    elif track_id:
        res = matias_request(connection, f"/status/document/{track_id}{query}", method="POST", token=token, timeout=timeout)
    else:
        res = matias_request(connection, f"/documents/{lookup_uuid}{query}", method="GET", token=token, timeout=timeout)
    classification, code, extracted = classify_matias_response(res)
    return {
        "response": res,
        "classification": classification,
        "code": code,
        "extracted": extracted,
    }
