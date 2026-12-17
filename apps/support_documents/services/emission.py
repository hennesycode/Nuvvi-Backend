from __future__ import annotations

import hashlib
import json
import uuid
from typing import Any

from django.db import transaction
from django.utils import timezone

from apps.invoicing.emission import _active_balance, emission_enabled_for
from apps.radian.services.matias_client import RadianIntegrationError, call_matias_radian
from apps.suppliers.models import SupplierProfile
from apps.support_documents.models import SupportDocument, SupportDocumentEmissionAttempt

from .configuration import evaluate_ds_readiness, get_or_create_ds_config
from .documents import persist_support_response_files
from .payloads import build_support_document_payload


class SupportEmissionError(Exception):
    def __init__(self, message: str, *, code: str = "ds_emission_error", status_code: int = 400):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def _is_dian_accepted(data: dict[str, Any]) -> tuple[bool, str, str]:
    resp = data.get("response") if isinstance(data.get("response"), dict) else data
    is_valid = resp.get("IsValid")
    status_code = str(resp.get("StatusCode") or "")
    err_obj = resp.get("ErrorMessage")
    err_msg = ""
    if isinstance(err_obj, dict) and err_obj.get("string"):
        err_msg = "; ".join(str(x) for x in err_obj["string"])
    elif isinstance(err_obj, str):
        err_msg = err_obj
    if not err_msg:
        err_msg = str(resp.get("StatusMessage") or data.get("message") or "")

    accepted = (str(is_valid).strip().lower() == "true" or is_valid is True) and status_code in {"00", "90", ""}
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

        if not simulate and locked.company.environment == "production":
            readiness = evaluate_ds_readiness(locked.company)
            if not readiness["ready_for_production"]:
                raise SupportEmissionError(
                    "Faltan requisitos para emitir Documento Soporte en producción: " + " ".join(readiness["missing"][:2]),
                    code="ds_not_ready_production",
                    status_code=403,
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

        cfg = get_or_create_ds_config(locked.company)
        is_patch_retry = bool(locked.status == SupportDocument.STATUS_REJECTED and locked.remote_uuid)
        attempt_num = locked.attempts.count() + 1
        idem_key = uuid.uuid4()
        payload = build_support_document_payload(
            locked,
            resolution_number=cfg.ds_resolution_number or locked.resolution_number,
            idempotency_key=str(locked.document_uuid),
        )
        payload_hash = hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode("utf-8")).hexdigest()

        locked.status = SupportDocument.STATUS_PROCESSING
        locked.last_error = ""
        locked.save(update_fields=["status", "last_error", "updated_at"])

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
        accepted, dian_code, dian_msg = _is_dian_accepted(data)

        with transaction.atomic():
            d = SupportDocument.objects.select_for_update().get(pk=locked.pk)
            d.remote_uuid = str(data.get("uuid") or d.remote_uuid or "")
            if accepted:
                d.status = SupportDocument.STATUS_VALIDATED
                d.cuds = str(data.get("XmlDocumentKey") or d.cuds or "")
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
            d.status = SupportDocument.STATUS_VERIFYING if is_uncertain else SupportDocument.STATUS_REJECTED
            d.last_error = exc.message
            d.save(update_fields=["status", "last_error", "updated_at"])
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
    """Consulta estado en MATIAS (unificando dataRecord/shipping_history) antes de reintentar."""
    from apps.dian.fiscal_engine import query_matias_status
    from apps.radian.services.matias_client import resolve_matias_context
    from apps.dian.matias_service import decrypt_secret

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
    data = extracted["primary"]
    if classification == "accepted":
        with transaction.atomic():
            locked = SupportDocument.objects.select_for_update().get(pk=doc.pk)
            locked.status = SupportDocument.STATUS_VALIDATED
            locked.remote_uuid = extracted["shipping_history_uuid"] or locked.remote_uuid
            locked.cuds = extracted["cufe"] or locked.cuds
            if extracted["fiscal_number"] and not locked.fiscal_number:
                locked.fiscal_number = extracted["fiscal_number"]
            locked.issue_date = locked.issue_date or timezone.now()
            locked.last_error = ""
            locked.save(update_fields=["status", "remote_uuid", "cuds", "fiscal_number", "issue_date", "last_error", "updated_at"])
            balance = _active_balance(locked.company)
            if balance and balance.committed_documents > 0:
                balance.committed_documents = max(0, balance.committed_documents - 1)
                balance.consumed_documents += 1
                balance.save(update_fields=["committed_documents", "consumed_documents", "updated_at"])
        persist_support_response_files(locked, data)
        return locked
    if classification == "rejected":
        msg = str((extracted["fiscal"] or {}).get("StatusMessage") or data.get("message") or "Documento Soporte rechazado.")
        doc.status = SupportDocument.STATUS_REJECTED
        doc.remote_uuid = extracted["shipping_history_uuid"] or doc.remote_uuid
        doc.last_error = msg
        doc.save(update_fields=["status", "remote_uuid", "last_error", "updated_at"])
    return doc
