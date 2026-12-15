from __future__ import annotations

import uuid
from typing import Any

from django.db import transaction
from django.utils import timezone

from apps.companies.models import Company
from apps.radian.models import RadianDocument, RadianEvent, RadianEventAttempt, RadianUsageRecord

from .configuration import get_or_create_radian_config
from .deadlines import sync_document_deadline
from .event_rules import validate_event_preconditions
from .matias_client import RadianIntegrationError, call_matias_radian
from .synchronization import compute_document_radian_state


def _is_dian_accepted_response(data: dict[str, Any]) -> bool:
    """Evalúa respuesta DIAN/MATIAS; HTTP 200 puede traer rechazo DIAN (IsValid='false')."""
    inner = data.get("data") if isinstance(data.get("data"), dict) else data
    is_valid = inner.get("IsValid")
    if isinstance(is_valid, bool):
        return is_valid
    if isinstance(is_valid, str):
        return is_valid.strip().lower() == "true"
    status_code = str(inner.get("StatusCode") or "")
    if status_code in {"00", "90"}:
        return True
    if status_code:
        return False
    return bool(data.get("success"))


def _record_event_usage(company: Company, env: str, doc: RadianDocument, event: RadianEvent) -> None:
    RadianUsageRecord.objects.get_or_create(
        idempotency_key=f"radian-event-{event.id}-{event.event_code}",
        defaults={
            "company": company,
            "environment": env,
            "usage_type": f"event_{event.event_code}",
            "document": doc,
            "event": event,
            "quantity": 1,
        },
    )


def send_individual_event(
    company: Company,
    document: RadianDocument,
    *,
    event_code: str,
    notes: str = "",
    claim_code: str = "",
    reception_person_uuid: str = "",
    source: str = "manual",
) -> RadianEvent:
    """Envía un evento 030/031/032/033 a MATIAS con bloqueo transaccional e idempotencia."""
    config = get_or_create_radian_config(company)

    with transaction.atomic():
        locked_doc = RadianDocument.objects.select_for_update().get(pk=document.pk, company=company)
        ok, error_msg = validate_event_preconditions(locked_doc, event_code, claim_code=claim_code)
        if not ok:
            raise RadianIntegrationError(error_msg, status_code=400, error_code="PRECONDITION_FAILED")

        event, _ = RadianEvent.objects.select_for_update().get_or_create(
            document=locked_doc,
            event_code=event_code,
            defaults={
                "company": company,
                "environment": config.environment,
                "status": RadianEvent.STATUS_PROCESSING,
                "claim_code": claim_code if event_code == RadianEvent.CODE_031 else "",
                "notes": (notes or "")[:200],
                "reception_person_uuid": reception_person_uuid or config.default_reception_person_uuid,
            },
        )
        if event.status == RadianEvent.STATUS_ACCEPTED:
            raise RadianIntegrationError("El evento ya fue validado y aceptado.", status_code=400)
        if event.status == RadianEvent.STATUS_PROCESSING and event.attempts.exists():
            raise RadianIntegrationError("El evento ya se está enviando a la DIAN.", status_code=409)

        event.status = RadianEvent.STATUS_PROCESSING
        event.claim_code = claim_code if event_code == RadianEvent.CODE_031 else ""
        event.notes = (notes or "")[:200]
        event.reception_person_uuid = reception_person_uuid or config.default_reception_person_uuid
        event.save(
            update_fields=["status", "claim_code", "notes", "reception_person_uuid", "updated_at"]
        )

        attempt_num = event.attempts.count() + 1
        attempt_key = uuid.uuid4()
        payload: dict[str, Any] = {"code": event_code}
        if event.notes:
            payload["notes"] = event.notes
        if event_code == RadianEvent.CODE_031:
            payload["claim_code"] = claim_code
        if event.reception_person_uuid:
            payload["reception_person_uuid"] = event.reception_person_uuid

        attempt = RadianEventAttempt.objects.create(
            event=event,
            attempt_number=attempt_num,
            idempotency_key=attempt_key,
            source=source,
            request_payload=payload,
        )

    # Ejecutar petición HTTP fuera de la transacción de BD larga, luego actualizar determinísticamente.
    try:
        res = call_matias_radian(
            company,
            f"/events/send/{locked_doc.cufe_cude}",
            method="POST",
            payload=payload,
            timeout=45,
        )
        data = res.get("data") or {}
        inner = data.get("data") if isinstance(data.get("data"), dict) else data
        accepted = _is_dian_accepted_response(data)

        with transaction.atomic():
            ev = RadianEvent.objects.select_for_update().get(pk=event.pk)
            doc_ref = RadianDocument.objects.select_for_update().get(pk=locked_doc.pk)
            ev.dian_response_payload = data
            ev.dian_status_code = str(inner.get("StatusCode") or "")
            ev.dian_status_message = str(inner.get("StatusMessage") or inner.get("ErrorMessage") or data.get("message") or "")
            ev.cude = str(inner.get("XmlDocumentKey") or ev.cude or "")

            if accepted:
                ev.status = RadianEvent.STATUS_ACCEPTED
                ev.event_at = ev.event_at or timezone.now()
                ev.last_error_code = ""
                ev.last_error_message = ""
                attempt.outcome = "accepted"
                _record_event_usage(company, config.environment, doc_ref, ev)
            else:
                ev.status = RadianEvent.STATUS_REJECTED
                ev.last_error_code = str(inner.get("StatusCode") or "DIAN_REJECTED")
                ev.last_error_message = ev.dian_status_message or "Evento rechazado por la DIAN."
                attempt.outcome = "rejected"
                attempt.error_code = ev.last_error_code
                attempt.error_message = ev.last_error_message
                if event_code == RadianEvent.CODE_031 and (
                    "LGC03" in ev.last_error_message or "032" in ev.last_error_message
                ):
                    from .recovery import escalate_to_fiscal_review

                    escalate_to_fiscal_review(
                        doc_ref,
                        problem_code="radian_031_requires_032_lgc03",
                        reason=(
                            "Se conservó la evidencia del reclamo comercial (código "
                            f"{claim_code}), pero la validación rechazó 031 sin evento 032 previo. "
                            "No se registró recibo de mercancía falso."
                        ),
                    )

            ev.save()
            attempt.http_status = res.get("status_code")
            attempt.response_payload = data
            attempt.save(update_fields=["http_status", "outcome", "error_code", "error_message", "response_payload"])

            doc_ref.radian_state = compute_document_radian_state(doc_ref)
            doc_ref.save(update_fields=["radian_state", "updated_at"])
            sync_document_deadline(doc_ref)
            return ev

    except RadianIntegrationError as exc:
        with transaction.atomic():
            ev = RadianEvent.objects.select_for_update().get(pk=event.pk)
            doc_ref = RadianDocument.objects.select_for_update().get(pk=locked_doc.pk)
            is_uncertain = exc.status_code in {0, 409, 500, 502, 503, 504}
            ev.status = RadianEvent.STATUS_UNKNOWN if is_uncertain else RadianEvent.STATUS_REJECTED
            ev.last_error_code = exc.error_code or f"HTTP_{exc.status_code}"
            ev.last_error_message = exc.message
            ev.save(update_fields=["status", "last_error_code", "last_error_message", "updated_at"])

            attempt.http_status = exc.status_code or None
            attempt.outcome = "uncertain" if is_uncertain else "rejected"
            attempt.error_code = ev.last_error_code
            attempt.error_message = exc.message
            attempt.response_payload = exc.payload
            attempt.save()

            doc_ref.radian_state = compute_document_radian_state(doc_ref)
            doc_ref.save(update_fields=["radian_state", "updated_at"])
        raise


def send_bulk_ack_030(
    company: Company,
    documents: list[RadianDocument],
    *,
    reception_person_uuid: str = "",
) -> dict[str, Any]:
    """Envía acuse 030 en bloque (máx. 50 documentos) usando POST /events/send-bulk."""
    if not documents:
        raise RadianIntegrationError("Debe seleccionar al menos un documento.", status_code=422)
    if len(documents) > 50:
        raise RadianIntegrationError("Máximo 50 documentos por envío en bloque.", status_code=422)

    config = get_or_create_radian_config(company)
    id_map = {d.matias_reception_id: d for d in documents if d.matias_reception_id}
    if not id_map:
        raise RadianIntegrationError(
            "Los documentos seleccionados no tienen identificador de recepción en MATIAS.",
            status_code=422,
        )

    payload: dict[str, Any] = {
        "document_ids": list(id_map.keys()),
        "code": RadianEvent.CODE_030,
    }
    person_uuid = reception_person_uuid or config.default_reception_person_uuid
    if person_uuid:
        payload["reception_person_uuid"] = person_uuid

    res = call_matias_radian(company, "/events/send-bulk", method="POST", payload=payload, timeout=60)
    data = res.get("data") or {}
    for item in data.get("results") or []:
        if not isinstance(item, dict):
            continue
        doc = id_map.get(item.get("document_id"))
        if not doc:
            continue
        doc_status = str(item.get("document_status") or "").upper()
        if doc_status in {
            RadianEvent.STATUS_PROCESSING,
            RadianEvent.STATUS_ACCEPTED,
            RadianEvent.STATUS_PENDING,
        }:
            ev, _ = RadianEvent.objects.update_or_create(
                document=doc,
                event_code=RadianEvent.CODE_030,
                defaults={
                    "company": company,
                    "environment": config.environment,
                    "matias_event_id": item.get("event_id"),
                    "status": doc_status,
                    "reception_person_uuid": person_uuid,
                },
            )
            if doc_status == RadianEvent.STATUS_ACCEPTED:
                _record_event_usage(company, config.environment, doc, ev)
            doc.radian_state = compute_document_radian_state(doc)
            doc.save(update_fields=["radian_state", "updated_at"])
    return data


def send_tacit_acceptance_034(
    company: Company,
    document: RadianDocument,
    *,
    notes: str = "",
    goods_receipt_id: str = "",
    goods_receipt_cude: str = "",
    goods_receipt_date: str = "",
) -> RadianEvent:
    """Emite evento 034 (Aceptación Tácita del Emisor) usando POST /events/tacit-acceptance/{trackId}."""
    config = get_or_create_radian_config(company)
    with transaction.atomic():
        locked_doc = RadianDocument.objects.select_for_update().get(pk=document.pk, company=company)
        ok, msg = validate_event_preconditions(locked_doc, RadianEvent.CODE_034)
        if not ok:
            raise RadianIntegrationError(msg, status_code=400, error_code="PRECONDITION_FAILED")

        payload: dict[str, Any] = {}
        if notes:
            payload["notes"] = notes
        if goods_receipt_id:
            payload["goods_receipt_id"] = goods_receipt_id
        if goods_receipt_cude:
            payload["goods_receipt_cude"] = goods_receipt_cude
        if goods_receipt_date:
            payload["goods_receipt_date"] = goods_receipt_date

        event, created = RadianEvent.objects.select_for_update().get_or_create(
            document=locked_doc,
            event_code=RadianEvent.CODE_034,
            defaults={
                "company": company,
                "environment": config.environment,
                "status": RadianEvent.STATUS_PROCESSING,
                "notes": (notes or "")[:200],
            },
        )
        if not created:
            if event.status == RadianEvent.STATUS_ACCEPTED:
                raise RadianIntegrationError("La aceptación tácita 034 ya fue aceptada.", error_code="already_accepted", status_code=409)
            event.status = RadianEvent.STATUS_PROCESSING
            event.notes = (notes or event.notes or "")[:200]
            event.save(update_fields=["status", "notes", "updated_at"])
        attempt = RadianEventAttempt.objects.create(
            event=event,
            attempt_number=event.attempts.count() + 1,
            source="manual",
            request_payload=payload,
        )

    try:
        res = call_matias_radian(
            company,
            f"/events/tacit-acceptance/{locked_doc.cufe_cude}",
            method="POST",
            payload=payload,
            timeout=45,
        )
        data = res.get("data") or {}
        accepted = _is_dian_accepted_response(data)
        inner = data.get("data") if isinstance(data.get("data"), dict) else data
        dian_code = str(inner.get("StatusCode") or "")
        dian_msg = str(inner.get("StatusMessage") or data.get("message") or "")
        with transaction.atomic():
            ev = RadianEvent.objects.select_for_update().get(pk=event.pk)
            doc_ref = RadianDocument.objects.select_for_update().get(pk=locked_doc.pk)
            if accepted or not dian_code:
                ev.status = RadianEvent.STATUS_ACCEPTED
                ev.event_number = str(data.get("event_number") or ev.event_number or "")
                ev.cude = str(data.get("cude") or ev.cude or "")
                ev.event_at = timezone.now()
                ev.dian_response_payload = data
                ev.dian_status_message = str(data.get("note") or data.get("message") or "Aceptación tácita registrada.")
                ev.save()
                attempt.http_status = res.get("status_code")
                attempt.outcome = "accepted"
                attempt.response_payload = data
                attempt.save(update_fields=["http_status", "outcome", "response_payload"])
                _record_event_usage(company, config.environment, doc_ref, ev)
            else:
                ev.status = RadianEvent.STATUS_REJECTED
                ev.dian_response_payload = data
                ev.dian_status_code = dian_code
                ev.dian_status_message = dian_msg or "Aceptación tácita rechazada."
                ev.save()
                attempt.http_status = res.get("status_code")
                attempt.outcome = "rejected"
                attempt.error_code = dian_code
                attempt.error_message = ev.dian_status_message
                attempt.response_payload = data
                attempt.save()
            doc_ref.radian_state = compute_document_radian_state(doc_ref)
            doc_ref.save(update_fields=["radian_state", "updated_at"])
            sync_document_deadline(doc_ref)
            return ev
    except RadianIntegrationError as exc:
        is_uncertain = exc.status_code in {0, 409, 500, 502, 503, 504}
        with transaction.atomic():
            ev = RadianEvent.objects.select_for_update().get(pk=event.pk)
            ev.status = RadianEvent.STATUS_UNKNOWN if is_uncertain else RadianEvent.STATUS_REJECTED
            ev.dian_status_code = exc.error_code or ""
            ev.dian_status_message = exc.message
            ev.dian_response_payload = exc.payload or {}
            ev.save(update_fields=["status", "dian_status_code", "dian_status_message", "dian_response_payload", "updated_at"])
            attempt.http_status = exc.status_code or None
            attempt.outcome = "unknown" if is_uncertain else "rejected"
            attempt.error_code = exc.error_code or "radian_034_error"
            attempt.error_message = exc.message
            attempt.response_payload = exc.payload or {}
            attempt.save()
        raise


def cancel_pending_event(company: Company, event: RadianEvent) -> RadianEvent:
    if event.status != RadianEvent.STATUS_PENDING:
        raise RadianIntegrationError("Solo se pueden cancelar eventos en estado PENDING.", status_code=400)
    if not event.matias_event_id:
        raise RadianIntegrationError("El evento no tiene identificador numérico de MATIAS.", status_code=400)

    call_matias_radian(company, f"/events/{event.matias_event_id}/cancel", method="POST", payload={})
    event.status = RadianEvent.STATUS_CANCELLED
    event.save(update_fields=["status", "updated_at"])
    event.document.radian_state = compute_document_radian_state(event.document)
    event.document.save(update_fields=["radian_state", "updated_at"])
    return event


def resend_event_email(company: Company, event: RadianEvent) -> dict[str, Any]:
    if not event.matias_event_id:
        raise RadianIntegrationError("El evento aún no tiene identificador en MATIAS para reenviar correo.", status_code=400)
    if event.send_mail_count >= 4:
        raise RadianIntegrationError("Se alcanzó el límite máximo de 4 correos por evento.", status_code=400)
    res = call_matias_radian(company, f"/events/send/mail/{event.matias_event_id}", method="POST", payload={})
    event.send_mail_count += 1
    event.save(update_fields=["send_mail_count", "updated_at"])
    return res.get("data") or {}


def reconcile_event_status(company: Company, event: RadianEvent) -> RadianEvent:
    """Consulta estado en DIAN/MATIAS sin reemitir (GET /events/status/{trackId})."""
    from .synchronization import sync_received_documents

    res = call_matias_radian(company, f"/events/status/{event.document.cufe_cude}", method="GET")
    data = res.get("data") or {}
    if event.document.direction == RadianDocument.DIRECTION_RECEIVED:
        sync_received_documents(company, track_id=event.document.cufe_cude, limit=5)
    event.refresh_from_db()
    if event.status == RadianEvent.STATUS_UNKNOWN and data.get("success"):
        event.dian_response_payload = data
        event.save(update_fields=["dian_response_payload", "updated_at"])
    return event


def delete_reception_document(company: Company, document: RadianDocument) -> None:
    """Elimina una recepción si no tiene eventos ACCEPTED ni PROCESSING."""
    if document.events.filter(
        status__in=[RadianEvent.STATUS_ACCEPTED, RadianEvent.STATUS_PROCESSING]
    ).exists():
        raise RadianIntegrationError(
            "No se puede eliminar una recepción con eventos aceptados o en procesamiento.",
            status_code=400,
        )
    if document.matias_reception_id:
        call_matias_radian(
            company,
            f"/events/document-receptions/{document.matias_reception_id}",
            method="DELETE",
        )
    document.events.exclude(status=RadianEvent.STATUS_ACCEPTED).delete()
    document.is_deleted = True
    document.save(update_fields=["is_deleted", "updated_at"])
