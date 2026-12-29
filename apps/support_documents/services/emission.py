from __future__ import annotations

import base64
import hashlib
import json
import re
import uuid
import xml.etree.ElementTree as ET
from typing import Any

from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.companies.models import Company

from apps.dian.fiscal_engine import extract_matias_error_message, extract_matias_shipping_record
from apps.invoicing.emission import _active_balance, _response_confirms_not_found, emission_enabled_for
from apps.radian.services.matias_client import RadianIntegrationError, call_matias_radian
from apps.suppliers.models import SupplierProfile
from apps.support_documents.models import SupportDocument, SupportDocumentEmissionAttempt

from .configuration import (
    DS_TYPE_DOCUMENT_ID,
    evaluate_ds_readiness,
    resolve_active_ds_resolution,
)
from .documents import persist_support_response_files
from .payloads import build_support_document_payload


class SupportEmissionError(Exception):
    def __init__(self, message: str, *, code: str = "ds_emission_error", status_code: int = 400, config_url: str = ""):
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.config_url = config_url


class SupportFiscalConflictError(SupportEmissionError):
    """Conflicto fiscal real (folio duplicado con CUDS distinto o CUDS duplicado); prohíbe renumerar."""

    def __init__(self, message: str, *, code: str = "fiscal_number_conflict"):
        super().__init__(message, code=code, status_code=409)


def _is_dian_accepted(data: dict[str, Any]) -> tuple[bool, str, str]:
    extracted = extract_matias_shipping_record(data)
    resp = extracted.get("fiscal") or (data.get("response") if isinstance(data.get("response"), dict) else data)
    is_valid = resp.get("IsValid")
    status_code = str(resp.get("StatusCode") or "").strip()
    xml_key = str(extracted.get("cufe") or data.get("XmlDocumentKey") or "").strip()
    warning_codes = set(extracted.get("warning_codes") or [])
    err_msg = extract_matias_error_message(extracted, default="")
    # HTTP 200 no equivale a aceptación: exigir IsValid=true, StatusCode=00
    # (o 90 únicamente con ALREADY_AUTHORIZED_RECOVERED) y XmlDocumentKey (CUDS).
    if "ALREADY_AUTHORIZED_OTHER_CONTENT" in warning_codes:
        return False, status_code or "ALREADY_AUTHORIZED_OTHER_CONTENT", err_msg
    valid_code = status_code == "00" or (
        status_code == "90" and "ALREADY_AUTHORIZED_RECOVERED" in warning_codes
    )
    accepted = (
        (str(is_valid).strip().lower() == "true" or is_valid is True)
        and valid_code
        and bool(xml_key)
    )
    return accepted, status_code, err_msg


def _local_xml_tag(tag: str) -> str:
    return tag.split("}", 1)[1] if "}" in tag else tag


def extract_xml_cbc_id(xml_bytes: bytes | None) -> str:
    """Extrae el <cbc:ID> raíz auténtico del XML UBL 2.1 (DS/NAS o XML embebido en AttachedDocument)."""
    if not xml_bytes:
        return ""
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return ""
    root_name = _local_xml_tag(root.tag)
    if root_name in {"Invoice", "CreditNote", "DebitNote"}:
        for child in root:
            if _local_xml_tag(child.tag) == "ID" and child.text and child.text.strip():
                return child.text.strip()
        return ""
    if root_name == "AttachedDocument":
        # En AttachedDocument, el XML fiscal firmado va en Attachment/ExternalReference/Description (CDATA).
        for elem in root.iter():
            if _local_xml_tag(elem.tag) == "Description" and elem.text and "<" in elem.text:
                nested = extract_xml_cbc_id(elem.text.encode("utf-8"))
                if nested:
                    return nested
    return ""


def split_fiscal_folio(folio: str, default_prefix: str = "") -> tuple[str, str, str]:
    """Separa (prefix, document_number, fiscal_number) preservando el folio fiscal literal."""
    cleaned = str(folio or "").strip()
    if not cleaned:
        return (default_prefix or "").strip(), "", ""
    if cleaned.isdigit():
        pref = (default_prefix or "").strip()
        return pref, cleaned, f"{pref}{cleaned}"
    match = re.match(r"^([A-Za-z][A-Za-z0-9]*?[-_]?)(\d+)$", cleaned)
    if match:
        pref_part, num_part = match.group(1), match.group(2)
        return pref_part, num_part, cleaned
    return (default_prefix or "").strip(), cleaned, cleaned


def extract_authentic_ds_folio(
    data: dict[str, Any] | None,
    *,
    default_prefix: str = "",
    xml_bytes: bytes | None = None,
) -> dict[str, str]:
    """Obtiene el folio fiscal auténtico desde XML UBL o respuesta MATIAS; jamás inventa ni incrementa."""
    raw = data if isinstance(data, dict) else {}

    # 1) Fuente primaria autoritativa: <cbc:ID> del XML UBL 2.1
    resolved_xml = xml_bytes
    if not resolved_xml and raw.get("XmlBase64Bytes"):
        try:
            resolved_xml = base64.b64decode(raw["XmlBase64Bytes"])
        except Exception:
            resolved_xml = None
    xml_id = extract_xml_cbc_id(resolved_xml)
    if xml_id:
        pref, num, full = split_fiscal_folio(xml_id, default_prefix)
        return {"fiscal_number": full, "prefix": pref, "document_number": num, "source": "xml"}

    # 2) Campos estructurados del registro de envío / respuesta MATIAS
    extracted = extract_matias_shipping_record(raw)
    primary = extracted.get("primary") or {}
    record = extracted.get("record") or {}
    nested = raw.get("data") if isinstance(raw.get("data"), dict) else {}
    for container in (primary, record, raw, nested):
        if not isinstance(container, dict):
            continue
        pref_hint = str(container.get("prefix") or default_prefix or "").strip()
        for key in ("fiscal_number", "document_number", "number"):
            val = container.get(key)
            if val is not None and str(val).strip():
                sval = str(val).strip()
                pref, num, full = split_fiscal_folio(sval, pref_hint)
                return {"fiscal_number": full, "prefix": pref, "document_number": num, "source": f"json:{key}"}

    # 3) Respaldo estricto: StatusMessage solo si incluye folio alfanumérico en mensaje de autorización
    fiscal = extracted.get("fiscal") if isinstance(extracted.get("fiscal"), dict) else {}
    msg = str(fiscal.get("StatusMessage") or "")
    if msg and "autorizad" in msg.lower():
        match = re.search(r"\b([A-Za-z]{2,10}-?\d{1,12})\b", msg.replace(",", " "))
        if match:
            pref, num, full = split_fiscal_folio(match.group(1), default_prefix)
            return {"fiscal_number": full, "prefix": pref, "document_number": num, "source": "status_message"}

    return {"fiscal_number": "", "prefix": (default_prefix or "").strip(), "document_number": "", "source": "missing"}


def is_support_record_simulated(obj) -> bool:
    """Determina si un DS/NAS es simulado (flag explícito o último intento aceptado en registros legados)."""
    if bool(getattr(obj, "is_simulated", False)):
        return True
    last_accepted = obj.attempts.filter(status="accepted").order_by("-attempt_number", "-created_at").first()
    if last_accepted is not None:
        return bool(last_accepted.simulated)
    # Si solo tiene intentos simulados y ninguno real, se trata como simulado.
    if obj.attempts.exists() and not obj.attempts.filter(simulated=False).exists():
        return True
    return False


def build_real_folio_key(company_id, environment: str, fiscal_number: str) -> str | None:
    clean = str(fiscal_number or "").strip()
    if not clean:
        return None
    return f"{company_id}:{environment}:{clean}"[:160]


def build_real_cuds_key(company_id, environment: str, cuds: str) -> str | None:
    clean = str(cuds or "").strip().lower()
    if not clean:
        return None
    return f"{company_id}:{environment}:{clean}"[:220]


def extract_xml_billing_reference(xml_bytes: bytes | None) -> dict[str, str]:
    """Extrae <cac:BillingReference> (ID y UUID) del XML UBL de una Nota de Ajuste o AttachedDocument."""
    if not xml_bytes:
        return {"id": "", "uuid": ""}
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return {"id": "", "uuid": ""}
    root_name = _local_xml_tag(root.tag)
    if root_name == "AttachedDocument":
        for elem in root.iter():
            if _local_xml_tag(elem.tag) == "Description" and elem.text and "<" in elem.text:
                nested = extract_xml_billing_reference(elem.text.encode("utf-8"))
                if nested["id"] or nested["uuid"]:
                    return nested
        return {"id": "", "uuid": ""}
    for child in root:
        if _local_xml_tag(child.tag) == "BillingReference":
            for ref in child:
                if _local_xml_tag(ref.tag).endswith("DocumentReference"):
                    ref_id = ""
                    ref_uuid = ""
                    for field in ref:
                        lname = _local_xml_tag(field.tag)
                        if lname == "ID" and field.text and field.text.strip():
                            ref_id = field.text.strip()
                        elif lname == "UUID" and field.text and field.text.strip():
                            ref_uuid = field.text.strip()
                    if ref_id or ref_uuid:
                        return {"id": ref_id, "uuid": ref_uuid}
    return {"id": "", "uuid": ""}


def detect_adjustment_note_reference_discrepancy(note) -> dict[str, Any] | None:
    """Detecta discrepancias históricas entre BillingReference del XML inmutable y el DS origen."""
    if is_support_record_simulated(note):
        return None
    if note.status != SupportDocument.STATUS_VALIDATED:
        return None
    src = note.source_document
    if not src:
        return None

    xml_bytes: bytes | None = None
    xml_file = note.files.filter(file_type="XML").order_by("-created_at").first()
    if xml_file is not None:
        try:
            from .documents import read_support_file_bytes

            xml_bytes = read_support_file_bytes(xml_file)
        except Exception:
            xml_bytes = None
    if not xml_bytes:
        acc = note.attempts.filter(status="accepted", simulated=False).order_by("-attempt_number", "-created_at").first()
        if acc and isinstance(acc.response_payload, dict) and acc.response_payload.get("XmlBase64Bytes"):
            try:
                xml_bytes = base64.b64decode(acc.response_payload["XmlBase64Bytes"])
            except Exception:
                xml_bytes = None

    ref = extract_xml_billing_reference(xml_bytes)
    xml_id = ref["id"]
    xml_uuid = ref["uuid"]
    src_folio = str(src.fiscal_number or "").strip()
    src_cuds = str(src.cuds or "").strip()
    snap_folio = str((note.source_snapshot or {}).get("fiscal_number") or "").strip()

    if not xml_id and not xml_uuid:
        # Sin XML disponible, solo advertir si el snapshot difiere del folio actual del DS origen.
        if snap_folio and src_folio and snap_folio != src_folio:
            return {
                "code": "source_snapshot_folio_mismatch",
                "severity": "warning",
                "xml_reference_id": "",
                "xml_reference_uuid": "",
                "source_fiscal_number": src_folio,
                "source_cuds": src_cuds,
                "snapshot_fiscal_number": snap_folio,
                "message": (
                    f"Referencia histórica conservada: el registro original apuntaba a {snap_folio}, "
                    f"pero el Documento Soporte origen tiene actualmente el folio fiscal auténtico {src_folio}."
                ),
            }
        return None

    if xml_uuid and src_cuds and xml_uuid.lower() != src_cuds.lower():
        return {
            "code": "billing_reference_uuid_mismatch",
            "severity": "error",
            "xml_reference_id": xml_id,
            "xml_reference_uuid": xml_uuid,
            "source_fiscal_number": src_folio,
            "source_cuds": src_cuds,
            "snapshot_fiscal_number": snap_folio,
            "message": (
                f"Discrepancia crítica: el UUID de BillingReference en el XML ({xml_uuid[:12]}…) no coincide "
                f"con el CUDS del Documento Soporte origen ({src_cuds[:12]}…)."
            ),
        }

    if xml_id and src_folio and xml_id != src_folio:
        return {
            "code": "billing_reference_id_mismatch",
            "severity": "warning",
            "xml_reference_id": xml_id,
            "xml_reference_uuid": xml_uuid,
            "source_fiscal_number": src_folio,
            "source_cuds": src_cuds,
            "snapshot_fiscal_number": snap_folio,
            "message": (
                f"Inconsistencia histórica: el XML aceptado contiene BillingReference.ID={xml_id}, "
                f"pero el UUID/CUDS apunta al Documento Soporte real {src_folio}. "
                "El XML y el snapshot histórico se conservan intactos sin reemitir."
            ),
        }
    return None


def assign_authentic_ds_number(
    model_cls,
    obj,
    data: dict[str, Any] | None,
    default_prefix: str,
    *,
    simulated: bool = False,
    xml_bytes: bytes | None = None,
) -> dict[str, Any]:
    """Asigna el folio fiscal auténtico de MATIAS/XML sin inventar consecutivos ni chocar con simulaciones."""
    clean_prefix = (obj.prefix or default_prefix or "DS").strip()

    if simulated:
        short_id = str(obj.id).replace("-", "")[:8].upper()
        sim_num = f"SIM-{short_id}"
        sim_folio = f"SIM-{clean_prefix}-{short_id}"
        obj.is_simulated = True
        obj.prefix = clean_prefix
        obj.document_number = sim_num
        obj.fiscal_number = sim_folio
        obj.real_folio_key = None
        obj.real_cuds_key = None
        return {"fiscal_number": sim_folio, "prefix": clean_prefix, "document_number": sim_num, "source": "simulated"}

    # Bloqueo determinista de la empresa dentro de la transacción para serializar asignaciones concurrentes DS/NAS.
    Company.objects.select_for_update().get(pk=obj.company_id)

    obj.is_simulated = False
    folio_info = extract_authentic_ds_folio(data, default_prefix=clean_prefix, xml_bytes=xml_bytes)
    candidate = folio_info["fiscal_number"]
    obj_cuds = str(obj.cuds or "").strip()

    base_qs = model_cls.objects.select_for_update().filter(
        company=obj.company,
        environment=obj.environment,
    ).exclude(pk=obj.pk)

    # Verificar duplicidad de CUDS entre documentos reales distintos (aislado por empresa y ambiente).
    if obj_cuds:
        for other in base_qs.filter(cuds__iexact=obj_cuds):
            if not is_support_record_simulated(other):
                raise SupportFiscalConflictError(
                    f"Conflicto de duplicidad: el CUDS ya pertenece al documento real {other.fiscal_number or other.id}. "
                    "No se renumeró el documento.",
                    code="duplicate_cuds",
                )

    if not candidate:
        # No inventar max_n + 1 jamás; dejar folio vacío para conciliación posterior.
        obj.document_number = ""
        obj.fiscal_number = ""
        obj.real_folio_key = None
        obj.real_cuds_key = build_real_cuds_key(obj.company_id, obj.environment, obj_cuds)
        return folio_info

    # Verificar colisión de folio fiscal exclusivamente contra documentos reales (ignorar simulaciones).
    for other in base_qs.filter(fiscal_number=candidate):
        if is_support_record_simulated(other):
            continue
        other_cuds = str(other.cuds or "").strip()
        if obj_cuds and other_cuds and obj_cuds.lower() == other_cuds.lower():
            raise SupportFiscalConflictError(
                f"Conflicto de duplicidad: el folio {candidate} y su CUDS ya están registrados en otro documento real ({other.id}).",
                code="duplicate_cuds",
            )
        raise SupportFiscalConflictError(
            f"Conflicto fiscal: el folio {candidate} ya pertenece a otro documento real en esta empresa y ambiente "
            f"(CUDS distinto). No se renumeró automáticamente.",
            code="fiscal_number_conflict",
        )

    obj.prefix = folio_info["prefix"] or clean_prefix
    obj.document_number = folio_info["document_number"]
    obj.fiscal_number = candidate
    obj.real_folio_key = build_real_folio_key(obj.company_id, obj.environment, candidate)
    obj.real_cuds_key = build_real_cuds_key(obj.company_id, obj.environment, obj_cuds)
    return folio_info


def emit_support_document(
    doc: SupportDocument,
    *,
    user=None,
    simulate: bool = False,
) -> SupportDocument:
    """Emite o reintenta (PATCH si fue rechazado) un Documento Soporte en MATIAS con idempotencia."""
    if not simulate and not emission_enabled_for(doc.company):
        raise SupportEmissionError(
            "La emisión electrónica en este ambiente está deshabilitada en la configuración del servidor.",
            code="emission_disabled",
            status_code=403,
        )

    # Pre-validación de resolución activa DS (tipo 11) fuera del lock DB y antes de reservar cupo o transmitir.
    resolved_res: dict[str, Any] = {"resolution_number": doc.resolution_number or "", "prefix": doc.prefix or "DS"}
    if not simulate and doc.status not in {
        SupportDocument.STATUS_VALIDATED,
        SupportDocument.STATUS_PROCESSING,
        SupportDocument.STATUS_VERIFYING,
    }:
        resolved_res = resolve_active_ds_resolution(doc.company, DS_TYPE_DOCUMENT_ID)
        if not resolved_res.get("resolution_number"):
            raise SupportEmissionError(
                "No existe una resolución fiscal activa y vigente para Documento Soporte (tipo 11) en esta empresa y ambiente. "
                "Sincroniza o configura la resolución en Configuración → Documento Soporte antes de emitir.",
                code="ds_resolution_missing",
                status_code=409,
                config_url="/app/configuracion?tab=dian",
            )

    with transaction.atomic():
        locked = SupportDocument.objects.select_for_update().select_related("supplier", "supplier__contact").get(pk=doc.pk)
        if locked.status in {SupportDocument.STATUS_VALIDATED, SupportDocument.STATUS_PROCESSING, SupportDocument.STATUS_VERIFYING}:
            raise SupportEmissionError(
                "El Documento Soporte ya está validado o en proceso de transmisión.",
                code="ds_already_processed",
                status_code=409,
            )

        if locked.supplier.invoicing_obligation != SupplierProfile.OBLIGATION_NOT_OBLIGATED:
            raise SupportEmissionError(
                "Confirma primero que el proveedor es No obligado a facturar antes de emitir el Documento Soporte.",
                code="supplier_classification_pending",
                status_code=400,
            )

        last_attempt = locked.attempts.order_by("-attempt_number", "-created_at").first()
        if not simulate and not locked.remote_uuid and last_attempt and last_attempt.status == "uncertain":
            raise SupportEmissionError(
                "El intento anterior quedó incierto sin UUID remoto confirmado. Concilia el estado antes de reintentar.",
                code="ds_requires_reconciliation",
                status_code=409,
            )

        if not simulate and locked.company.environment == "production":
            readiness = evaluate_ds_readiness(locked.company)
            if not readiness["ready_for_production"]:
                raise SupportEmissionError(
                    "Faltan requisitos para emitir Documento Soporte en producción: " + " ".join(readiness["missing"][:2]),
                    code="ds_not_ready_production",
                    status_code=403,
                    config_url="/app/configuracion?tab=dian",
                )

        # Reservar cupo si no está en modo simulado y si existe balance activo
        balance = _active_balance(locked.company)
        reserved_balance_id = None
        if not simulate and balance is not None:
            if balance.consumed_documents + balance.committed_documents + 1 > balance.quota:
                raise SupportEmissionError("Cupo insuficiente para emitir Documento Soporte.", code="quota_exhausted", status_code=402)
            balance.committed_documents += 1
            balance.save(update_fields=["committed_documents", "updated_at"])
            reserved_balance_id = balance.id

        is_patch_retry = bool(locked.status == SupportDocument.STATUS_REJECTED and locked.remote_uuid)
        attempt_num = (last_attempt.attempt_number + 1) if last_attempt else 1
        idem_key = uuid.uuid4()
        if not simulate:
            locked.resolution_number = str(resolved_res.get("resolution_number") or "").strip()
            locked.prefix = str(resolved_res.get("prefix") or locked.prefix or "DS").strip()
        payload = build_support_document_payload(
            locked,
            resolution_number=locked.resolution_number,
            idempotency_key=str(locked.document_uuid),
        )
        payload_hash = hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode("utf-8")).hexdigest()

        locked.status = SupportDocument.STATUS_PROCESSING
        locked.last_error = ""
        locked.save(update_fields=["resolution_number", "prefix", "status", "last_error", "updated_at"])

        attempt = SupportDocumentEmissionAttempt.objects.create(
            document=locked,
            attempt_number=attempt_num,
            idempotency_key=idem_key,
            status="sending",
            payload_hash=payload_hash,
            request_payload=payload,
            simulated=simulate,
        )

    if simulate:
        sim_cuds = hashlib.sha384(f"SIM-DS-{locked.id}".encode("utf-8")).hexdigest()
        with transaction.atomic():
            d = SupportDocument.objects.select_for_update().get(pk=locked.pk)
            folio_info = assign_authentic_ds_number(SupportDocument, d, {}, "DS", simulated=True)
            sim_num = folio_info["fiscal_number"]
            sim_resp = {
                "uuid": str(locked.document_uuid),
                "XmlDocumentKey": sim_cuds,
                "document_number": sim_num,
                "response": {"IsValid": "true", "StatusCode": "00", "StatusMessage": f"Documento Soporte {sim_num} simulado."},
                "success": True,
            }
            d.status = SupportDocument.STATUS_VALIDATED
            d.is_simulated = True
            d.cuds = sim_cuds
            d.issue_date = timezone.now()
            d.remote_uuid = str(locked.document_uuid)
            d.save()
            attempt.status = "accepted"
            attempt.http_status = 200
            attempt.response_payload = sim_resp
            attempt.save()
            persist_support_response_files(d, sim_resp)
            return d

    endpoint = (
        f"/auto-increment/support-documents/{locked.remote_uuid}"
        if is_patch_retry
        else "/auto-increment/support-documents"
    )
    method = "PATCH" if is_patch_retry else "POST"

    try:
        res = call_matias_radian(locked.company, endpoint, method=method, payload=payload, timeout=45)
        data = res.get("data") or {}
        extracted = extract_matias_shipping_record(data)
        accepted, dian_code, dian_msg = _is_dian_accepted(data)

        conflict_exc: SupportFiscalConflictError | None = None
        with transaction.atomic():
            d = SupportDocument.objects.select_for_update().get(pk=locked.pk)
            d.remote_uuid = str(extracted.get("shipping_history_uuid") or data.get("uuid") or d.remote_uuid or "")
            if accepted:
                d.cuds = str(extracted.get("cufe") or data.get("XmlDocumentKey") or d.cuds or "")
                try:
                    folio_info = assign_authentic_ds_number(SupportDocument, d, data, "DS", simulated=False)
                except SupportFiscalConflictError as exc:
                    conflict_exc = exc
                    d.status = SupportDocument.STATUS_REQUIRES_ATTENTION
                    d.last_error = str(exc)
                    attempt.status = "conflict"
                    attempt.error_code = exc.code
                    attempt.error_message = str(exc)
                else:
                    d.status = SupportDocument.STATUS_VALIDATED
                    d.is_simulated = False
                    d.issue_date = d.issue_date or timezone.now()
                    qr = data.get("qr") if isinstance(data.get("qr"), dict) else {}
                    d.qr_url = str(qr.get("qrDian") or "")
                    d.qr_data = str(qr.get("data") or "")
                    if not d.fiscal_number:
                        d.last_error = (
                            "Validado ante DIAN sin folio fiscal en la respuesta; ejecuta conciliación para obtener el consecutivo real."
                        )
                        attempt.error_code = "MISSING_FISCAL_NUMBER"
                        attempt.error_message = d.last_error
                    else:
                        d.last_error = ""
                    attempt.status = "accepted"
                    if reserved_balance_id:
                        b = _active_balance(d.company)
                        if b:
                            b.committed_documents = max(b.committed_documents - 1, 0)
                            b.consumed_documents += 1
                            b.save(update_fields=["committed_documents", "consumed_documents", "updated_at"])
                            try:
                                from apps.subscriptions.matias_quota_service import sync_subscription_counters_from_balance

                                sync_subscription_counters_from_balance(d.company)
                            except Exception:
                                pass
                    persist_support_response_files(d, data)
            else:
                d.status = SupportDocument.STATUS_REJECTED
                d.last_error = dian_msg or "Documento Soporte rechazado por la DIAN."
                attempt.status = "rejected"
                attempt.error_code = dian_code or "DIAN_REJECTED"
                attempt.error_message = d.last_error
                if reserved_balance_id:
                    b = _active_balance(d.company)
                    if b:
                        b.committed_documents = max(b.committed_documents - 1, 0)
                        b.save(update_fields=["committed_documents", "updated_at"])

            d.save()
            attempt.http_status = res.get("status_code")
            attempt.response_payload = data
            attempt.save()
            if conflict_exc is None:
                return d
        raise conflict_exc

    except RadianIntegrationError as exc:
        with transaction.atomic():
            d = SupportDocument.objects.select_for_update().get(pk=locked.pk)
            is_uncertain = exc.status_code in {0, 409, 500, 502, 503, 504}
            exc_extracted = extract_matias_shipping_record(exc.payload) if isinstance(exc.payload, dict) else {}
            exc_uuid = str(exc_extracted.get("shipping_history_uuid") or (exc.payload.get("uuid") if isinstance(exc.payload, dict) else "") or "")
            if exc_uuid and not d.remote_uuid:
                d.remote_uuid = exc_uuid
            d.status = SupportDocument.STATUS_VERIFYING if is_uncertain else SupportDocument.STATUS_REJECTED
            d.last_error = exc.message
            d.save(update_fields=["remote_uuid", "status", "last_error", "updated_at"])
            attempt.http_status = exc.status_code or None
            attempt.status = "uncertain" if is_uncertain else "rejected"
            attempt.error_code = exc.error_code or f"HTTP_{exc.status_code}"
            attempt.error_message = exc.message
            attempt.response_payload = exc.payload
            attempt.save()
            if not is_uncertain and reserved_balance_id:
                b = _active_balance(d.company)
                if b:
                    b.committed_documents = max(b.committed_documents - 1, 0)
                    b.save(update_fields=["committed_documents", "updated_at"])
        raise SupportEmissionError(exc.message, code=exc.error_code or "ds_matias_error", status_code=exc.status_code or 503) from exc


def reconcile_support_document(doc: SupportDocument) -> SupportDocument:
    """Consulta estado en el servicio fiscal antes de reintentar; nunca reemite aceptados ni inciertos."""
    from apps.dian.fiscal_engine import query_matias_status
    from apps.radian.services.matias_client import resolve_matias_context
    from apps.dian.matias_service import decrypt_secret

    if doc.status == SupportDocument.STATUS_VALIDATED:
        return doc

    conn, link = resolve_matias_context(doc.company)
    token = decrypt_secret(conn.encrypted_access_token)
    lookup_uuid = doc.remote_uuid or str(doc.document_uuid)
    q_res = query_matias_status(
        conn,
        token=token,
        client_uuid=(link.matias_client_uuid if link else "") or "",
        lookup_uuid=lookup_uuid,
        track_id=doc.cuds if doc.cuds else "",
    )
    classification = q_res["classification"]
    extracted = q_res["extracted"]
    data = extracted.get("raw") or extracted.get("primary") or {}
    last_att = doc.attempts.order_by("-attempt_number", "-created_at").first()

    if classification == "accepted":
        conflict_exc: SupportFiscalConflictError | None = None
        with transaction.atomic():
            locked = SupportDocument.objects.select_for_update().get(pk=doc.pk)
            if locked.status == SupportDocument.STATUS_VALIDATED:
                return locked
            locked.remote_uuid = extracted["shipping_history_uuid"] or locked.remote_uuid
            locked.cuds = extracted["cufe"] or locked.cuds
            try:
                assign_authentic_ds_number(SupportDocument, locked, data, "DS", simulated=False)
            except SupportFiscalConflictError as exc:
                conflict_exc = exc
                locked.status = SupportDocument.STATUS_REQUIRES_ATTENTION
                locked.last_error = str(exc)
                locked.save(update_fields=["status", "remote_uuid", "cuds", "last_error", "updated_at"])
                if last_att and not last_att.simulated and last_att.status in {"uncertain", "sending"}:
                    last_att.status = "conflict"
                    last_att.error_code = exc.code
                    last_att.error_message = str(exc)
                    last_att.response_payload = data
                    last_att.save(update_fields=["status", "error_code", "error_message", "response_payload"])
            else:
                locked.status = SupportDocument.STATUS_VALIDATED
                locked.is_simulated = False
                locked.issue_date = locked.issue_date or timezone.now()
                locked.last_error = (
                    ""
                    if locked.fiscal_number
                    else "Validado ante DIAN sin folio fiscal en la respuesta; ejecuta conciliación para obtener el consecutivo real."
                )
                locked.save(
                    update_fields=[
                        "status",
                        "is_simulated",
                        "remote_uuid",
                        "cuds",
                        "prefix",
                        "document_number",
                        "fiscal_number",
                        "real_folio_key",
                        "real_cuds_key",
                        "issue_date",
                        "last_error",
                        "updated_at",
                    ]
                )
                if last_att and not last_att.simulated and last_att.status in {"uncertain", "sending"}:
                    balance = _active_balance(locked.company)
                    if balance:
                        balance.committed_documents = max(0, balance.committed_documents - 1)
                        balance.consumed_documents += 1
                        balance.save(update_fields=["committed_documents", "consumed_documents", "updated_at"])
                    last_att.status = "accepted"
                    last_att.response_payload = data
                    last_att.save(update_fields=["status", "response_payload"])
        if conflict_exc is not None:
            raise conflict_exc
        persist_support_response_files(locked, data)
        return locked

    if classification == "rejected":
        msg = extract_matias_error_message(extracted, response=q_res.get("response"), default="Documento Soporte rechazado.")
        with transaction.atomic():
            locked = SupportDocument.objects.select_for_update().get(pk=doc.pk)
            locked.status = SupportDocument.STATUS_REJECTED
            locked.remote_uuid = extracted["shipping_history_uuid"] or locked.remote_uuid
            locked.last_error = msg
            locked.save(update_fields=["status", "remote_uuid", "last_error", "updated_at"])
            if last_att and not last_att.simulated and last_att.status in {"uncertain", "sending"}:
                balance = _active_balance(locked.company)
                if balance:
                    balance.committed_documents = max(0, balance.committed_documents - 1)
                    balance.save(update_fields=["committed_documents", "updated_at"])
                last_att.status = "rejected"
                last_att.error_message = msg
                last_att.save(update_fields=["status", "error_message"])
        return locked

    # Ausencia explícita confirmada por el proveedor -> permite corregir y reintentar el mismo registro.
    used_uuid_lookup = not bool(doc.cuds)
    if (
        doc.status == SupportDocument.STATUS_VERIFYING
        and _response_confirms_not_found(q_res.get("response"), used_uuid_lookup=used_uuid_lookup)
    ):
        with transaction.atomic():
            locked = SupportDocument.objects.select_for_update().get(pk=doc.pk)
            if last_att and not last_att.simulated and last_att.status in {"uncertain", "sending"}:
                balance = _active_balance(locked.company)
                if balance:
                    balance.committed_documents = max(0, balance.committed_documents - 1)
                    balance.save(update_fields=["committed_documents", "updated_at"])
                last_att.status = "rejected"
                last_att.error_message = "Verificado en el servicio fiscal: el documento no existe. Habilitado para corrección y reintento."
                last_att.save(update_fields=["status", "error_message"])
            locked.status = SupportDocument.STATUS_REJECTED
            locked.remote_uuid = ""
            locked.last_error = "No existe registro en el servicio fiscal; puedes corregir y reintentar este mismo documento."
            locked.save(update_fields=["status", "remote_uuid", "last_error", "updated_at"])
        return locked

    return doc
