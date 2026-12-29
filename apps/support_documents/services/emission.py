from __future__ import annotations

import hashlib
import json
import uuid
from typing import Any

from django.db import transaction
from django.utils import timezone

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


def assign_unique_ds_number(model_cls, obj, data: dict, default_prefix: str) -> None:
    """Asigna el consecutivo real de MATIAS y evita colisiones locales si Sandbox repite número."""
    from apps.dian.fiscal_engine import extract_matias_shipping_record

    prefix = obj.prefix or default_prefix
    extracted = extract_matias_shipping_record(data)
    raw_num = str(data.get("number") or data.get("document_number") or "").strip()
    if not raw_num and extracted.get("fiscal_number"):
        ext_fn = str(extracted["fiscal_number"]).strip()
        raw_num = ext_fn[len(prefix):] if ext_fn.startswith(prefix) else ext_fn

    existing_qs = model_cls.objects.filter(
        company=obj.company,
        environment=obj.environment,
    ).exclude(pk=obj.pk)

    candidate = f"{prefix}{raw_num}" if raw_num else ""
    if not candidate or existing_qs.filter(fiscal_number=candidate).exists():
        max_n = 0
        for fn in existing_qs.exclude(fiscal_number="").values_list("fiscal_number", flat=True):
            tail = str(fn)
            if tail.startswith(prefix):
                tail = tail[len(prefix):]
            if tail.isdigit():
                max_n = max(max_n, int(tail))
        raw_num = str(max_n + 1)
        candidate = f"{prefix}{raw_num}"

    obj.document_number = raw_num
    obj.fiscal_number = candidate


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
        sim_num = f"{locked.prefix or 'DS'}{attempt_num}"
        sim_resp = {
            "uuid": str(locked.document_uuid),
            "XmlDocumentKey": sim_cuds,
            "response": {"IsValid": "true", "StatusCode": "00", "StatusMessage": f"Documento Soporte {sim_num} simulado."},
            "success": True,
        }
        with transaction.atomic():
            d = SupportDocument.objects.select_for_update().get(pk=locked.pk)
            d.status = SupportDocument.STATUS_VALIDATED
            d.fiscal_number = sim_num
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

        with transaction.atomic():
            d = SupportDocument.objects.select_for_update().get(pk=locked.pk)
            d.remote_uuid = str(extracted.get("shipping_history_uuid") or data.get("uuid") or d.remote_uuid or "")
            if accepted:
                d.status = SupportDocument.STATUS_VALIDATED
                d.cuds = str(extracted.get("cufe") or data.get("XmlDocumentKey") or d.cuds or "")
                d.issue_date = d.issue_date or timezone.now()
                qr = data.get("qr") if isinstance(data.get("qr"), dict) else {}
                d.qr_url = str(qr.get("qrDian") or "")
                d.qr_data = str(qr.get("data") or "")
                assign_unique_ds_number(SupportDocument, d, data, "DS")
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
            return d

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
        with transaction.atomic():
            locked = SupportDocument.objects.select_for_update().get(pk=doc.pk)
            if locked.status == SupportDocument.STATUS_VALIDATED:
                return locked
            locked.status = SupportDocument.STATUS_VALIDATED
            locked.remote_uuid = extracted["shipping_history_uuid"] or locked.remote_uuid
            locked.cuds = extracted["cufe"] or locked.cuds
            if extracted["fiscal_number"] and not locked.fiscal_number:
                assign_unique_ds_number(SupportDocument, locked, data, "DS")
            locked.issue_date = locked.issue_date or timezone.now()
            locked.last_error = ""
            locked.save(update_fields=["status", "remote_uuid", "cuds", "fiscal_number", "issue_date", "last_error", "updated_at"])
            if last_att and not last_att.simulated and last_att.status in {"uncertain", "sending"}:
                balance = _active_balance(locked.company)
                if balance:
                    balance.committed_documents = max(0, balance.committed_documents - 1)
                    balance.consumed_documents += 1
                    balance.save(update_fields=["committed_documents", "consumed_documents", "updated_at"])
                last_att.status = "accepted"
                last_att.response_payload = data
                last_att.save(update_fields=["status", "response_payload"])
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
